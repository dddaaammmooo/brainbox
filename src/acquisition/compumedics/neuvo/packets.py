"""Neuvo message encoding/decoding (pure functions, no I/O).

Every TCP message, in both directions, is::

    <u32 type> <u32 length> <payload>

Host->device: ``length`` is the number of u32 payload words (hosts may send the
8-byte header and the payload as separate writes). Device->host: sizes are
fixed per type, except compressed DATA, where ``length`` is the payload size
in bytes. All fields are little-endian.
"""

import math
import socket
import struct
from dataclasses import dataclass, field
from typing import Iterable, List, Optional, Sequence, Tuple

from ..common.net import ip_to_u32, u32_to_ip
from .constants import (AMP_DESCRIPTION_SIZE, AUX_CHANNELS, AUX_SIZE, BEACON_SIZE, BLOCK_WORDS,
                        CHANNELS_PER_AMP, COMPRESSED_VALUES, DELTA_ESCAPE, DESCRIPTIONS_SIZE,
                        HEADER_SIZE, IMPEDANCE_THRESHOLD_CODES, INFO_SIZE, MAX_AMPLIFIERS,
                        NEW_DIGITAL_BOARD_PN, REV_COMPRESSED, REV_RATE_COMMAND, SHORT_INFO_SIZE,
                        TIME_SYNC_SIZE, VPB_NUMERATOR_UV, AuxTag, BeaconCommand, Command, Message,
                        OptionFlags, OxStatus)

HEADER = struct.Struct("<II")


class ProtocolError(ValueError):
    """Data did not match the expected Neuvo layout."""


# --- framing ------------------------------------------------------------------

def pack_header(msg_type: int, length: int) -> bytes:
    """Build the header of a message."""
    return HEADER.pack(msg_type & 0xFFFFFFFF, length & 0xFFFFFFFF)


def unpack_header(data: bytes) -> Tuple[int, int]:
    """Return type and length from the header of a message."""
    if len(data) < HEADER_SIZE:
        raise ProtocolError(f"header needs 8 bytes, got {len(data)}")
    return HEADER.unpack_from(data)


def build_message(msg_type: int, payload: bytes, length: Optional[int] = None) -> bytes:
    """Device->host message; ``length`` defaults to the payload size in bytes."""
    return pack_header(msg_type, len(payload) if length is None else length) + payload


# --- host -> device commands -------------------------------------------------

def build_command(cmd: int, *words: int) -> bytes:
    """Header (word count) + u32 words."""
    return pack_header(cmd, len(words)) + struct.pack(f"<{len(words)}I", *(w & 0xFFFFFFFF for w in words))


def parse_command(data: bytes) -> Tuple[int, Tuple[int, ...]]:
    """Return the number of a command and its parameters."""
    cmd, n = unpack_header(data)
    if len(data) < HEADER_SIZE + 4 * n:
        raise ProtocolError(f"command 0x{cmd:X} truncated: {n} words announced")
    return cmd, struct.unpack_from(f"<{n}I", data, HEADER_SIZE)


def cmd_acquire(on: bool) -> bytes:
    """Build the command that starts or stops the stream."""
    return build_command(Command.ACQUIRE, int(bool(on)))


def cmd_acquire_at_rate(rate: int) -> bytes:
    """Start streaming at ``rate`` Hz, or stop with ``rate=0``."""
    return build_command(Command.ACQUIRE_AT_RATE, rate)


def start_stop_command(on: bool, rate: int, revision: float) -> bytes:
    """Firmware 1.06 < rev < 3.0 takes ACQUIRE_AT_RATE, everything else
    takes ACQUIRE."""
    if revision < REV_COMPRESSED and revision > REV_RATE_COMMAND:
        return cmd_acquire_at_rate(rate if on else 0)
    return cmd_acquire(on)


def cmd_impedance(on: bool) -> bytes:
    """Build the command that switches the impedance test signal."""
    return build_command(Command.IMPEDANCE, int(bool(on)))


def cmd_cal_signal(on: bool) -> bytes:
    """Build the command that switches the calibration signal."""
    return build_command(Command.CAL_SIGNAL, int(bool(on)))


def cmd_photic_enable(on: bool) -> bytes:
    """Build the command that switches the photic stimulator."""
    return build_command(Command.PHOTIC_ENABLE, int(bool(on)))


def cmd_photic_params(frequency: int, brightness: int) -> bytes:
    """Build the command that sets the frequency and brightness of the flashes."""
    return build_command(Command.PHOTIC_PARAMS, frequency, brightness)


def cmd_get_descriptions() -> bytes:
    """Build the command that asks for the descriptions of the amplifiers."""
    return build_command(Command.GET_DESCRIPTIONS, 0)


def cmd_time_sync(host_ms: int) -> bytes:
    """Build the command that sends the time of the host in milliseconds."""
    return build_command(Command.TIME_SYNC, host_ms)


def cmd_impedance_leds(amplifier: int, threshold_code: int, mask: bytes) -> bytes:
    """11 words: amplifier, threshold LED code, then the 9 mask bytes one per
    word. See :func:`impedance_led_mask`."""
    if len(mask) != 9:
        raise ValueError("LED mask is 9 bytes")
    return build_command(Command.IMPEDANCE_LEDS, amplifier, threshold_code, *mask)


# --- INFO / SHORT_INFO -------------------------------------------------------

_INFO_HEAD = struct.Struct("<IfIII")
_CAL_FLOATS = MAX_AMPLIFIERS * CHANNELS_PER_AMP


@dataclass
class DeviceInfo:
    """Type 0 message (0x8d4 bytes).

    ``gains``/``offsets`` are [amplifier][channel] floats; a raw count becomes
    ``int((raw - offset) * gain)``."""
    n_amplifiers: int
    volts_per_bit: float          # used until DESCRIPTIONS gives per-amp gains
    words_per_packet: int         # uncompressed DATA payload size in u32 words
    unknown_0c: int               # meaning unknown
    samples_per_packet: int
    gains: List[List[float]] = field(default_factory=list)
    offsets: List[List[float]] = field(default_factory=list)

    def __post_init__(self):
        """Fill in neutral gains and offsets if none are given."""
        if not self.gains:
            self.gains = [[1.0] * CHANNELS_PER_AMP for _ in range(MAX_AMPLIFIERS)]
        if not self.offsets:
            self.offsets = [[0.0] * CHANNELS_PER_AMP for _ in range(MAX_AMPLIFIERS)]

    @property
    def max_compressed_size(self) -> int:
        """Worst-case compressed DATA payload size (6 bytes per value)."""
        return self.words_per_packet * 6

    def encode(self) -> bytes:
        """Return the message as bytes."""
        body = _INFO_HEAD.pack(self.n_amplifiers, self.volts_per_bit, self.words_per_packet,
                               self.unknown_0c, self.samples_per_packet)
        g = [v for amp in self.gains for v in amp]
        o = [v for amp in self.offsets for v in amp]
        return body + struct.pack(f"<{_CAL_FLOATS}f", *g) + struct.pack(f"<{_CAL_FLOATS}f", *o)


def parse_info(payload: bytes) -> DeviceInfo:
    """Decode the description of the stream."""
    if len(payload) < INFO_SIZE:
        raise ProtocolError(f"INFO needs {INFO_SIZE} bytes, got {len(payload)}")
    n, vpb, words, unk, nsamp = _INFO_HEAD.unpack_from(payload)
    g = struct.unpack_from(f"<{_CAL_FLOATS}f", payload, 0x14)
    o = struct.unpack_from(f"<{_CAL_FLOATS}f", payload, 0x14 + 4 * _CAL_FLOATS)
    split = lambda f: [list(f[i * CHANNELS_PER_AMP:(i + 1) * CHANNELS_PER_AMP]) for i in range(MAX_AMPLIFIERS)]
    return DeviceInfo(n, vpb, words, unk, nsamp, split(g), split(o))


def parse_short_info(payload: bytes) -> DeviceInfo:
    """Type 10: same 5 header words, no calibration. The meaning of word 1
    is not specified; it is decoded as a float only for symmetry."""
    if len(payload) < SHORT_INFO_SIZE:
        raise ProtocolError("SHORT_INFO needs 20 bytes")
    return DeviceInfo(*_INFO_HEAD.unpack_from(payload))


def encode_short_info(info: DeviceInfo) -> bytes:
    """Encode only the head of the description, without gains and offsets."""
    return _INFO_HEAD.pack(info.n_amplifiers, info.volts_per_bit, info.words_per_packet,
                           info.unknown_0c, info.samples_per_packet)


# --- DESCRIPTIONS ------------------------------------------------------------

# (name, offset, size) inside each 0x5c record; strings are UTF-16LE
_DESC_STRINGS = (("fw_rev", 0x00, 6), ("ab_pn", 0x06, 10), ("ab_sn", 0x10, 10), ("ab_rev", 0x1A, 6),
                 ("db_pn", 0x20, 10), ("db_sn", 0x2A, 10), ("db_rev", 0x34, 6),
                 ("lb_pn", 0x3A, 10), ("lb_sn", 0x44, 10), ("lb_rev", 0x4E, 6))


def _wstr(raw: bytes) -> str:
    """Decode a UTF-16 string that ends with a zero."""
    s = raw.decode("utf-16le", "replace")
    return s.split("\0", 1)[0]


@dataclass
class AmplifierDescription:
    """One 0x5c-byte record of a DESCRIPTIONS message. AB/DB/LB = analog,
    digital and (presumably) LED/link board part number, serial, revision."""
    fw_rev: str = ""
    ab_pn: str = ""
    ab_sn: str = ""
    ab_rev: str = ""
    db_pn: str = ""
    db_sn: str = ""
    db_rev: str = ""
    lb_pn: str = ""
    lb_sn: str = ""
    lb_rev: str = ""
    ac_gain: float = 0.0      # +0x54, only displayed
    dc_gain: float = 0.0      # +0x58, sets volts per count

    @property
    def present(self) -> bool:
        """Whether there is an amplifier at this position."""
        return self.dc_gain > 0

    @property
    def volts_per_bit(self) -> float:
        """(0.298 uV / DCGain) / 1e6."""
        return (VPB_NUMERATOR_UV / self.dc_gain) / 1e6 if self.dc_gain else 0.0

    @property
    def new_digital_board(self) -> bool:
        """Whether the amplifier has the newer digital board."""
        return self.db_pn == NEW_DIGITAL_BOARD_PN

    def encode(self) -> bytes:
        """Return the description as bytes."""
        out = bytearray(AMP_DESCRIPTION_SIZE)
        for name, off, size in _DESC_STRINGS:
            raw = getattr(self, name).encode("utf-16le")[:size - 2]
            out[off:off + len(raw)] = raw
        struct.pack_into("<ff", out, 0x54, self.ac_gain, self.dc_gain)
        return bytes(out)


def parse_descriptions(payload: bytes) -> List[AmplifierDescription]:
    """Decode the descriptions of all amplifiers."""
    if len(payload) < DESCRIPTIONS_SIZE:
        raise ProtocolError(f"DESCRIPTIONS needs {DESCRIPTIONS_SIZE} bytes, got {len(payload)}")
    out = []
    for i in range(MAX_AMPLIFIERS):
        rec = payload[i * AMP_DESCRIPTION_SIZE:(i + 1) * AMP_DESCRIPTION_SIZE]
        kw = {name: _wstr(rec[off:off + size]) for name, off, size in _DESC_STRINGS}
        kw["ac_gain"], kw["dc_gain"] = struct.unpack_from("<ff", rec, 0x54)
        out.append(AmplifierDescription(**kw))
    return out


def encode_descriptions(descs: Sequence[AmplifierDescription]) -> bytes:
    """Encode the descriptions of all amplifiers."""
    descs = list(descs) + [AmplifierDescription()] * (MAX_AMPLIFIERS - len(descs))
    return b"".join(d.encode() for d in descs[:MAX_AMPLIFIERS])


# --- TIME_SYNC reply ---------------------------------------------------------

@dataclass
class TimeSyncReply:
    """Type 12 (16 bytes). Word 0 is likely an echo of the host time and can
    be ignored. The u64 at +8 is likely device time in ns derived from the
    32-bit sample counter; hosts add counter wraps * 2**32 * 1e9 / rate."""
    word0: int
    word1: int
    device_ns: int

    def encode(self) -> bytes:
        """Return the reply as bytes."""
        return struct.pack("<IIQ", self.word0, self.word1, self.device_ns)


def parse_time_sync(payload: bytes) -> TimeSyncReply:
    """Decode the reply with the time of the amplifier."""
    if len(payload) < TIME_SYNC_SIZE:
        raise ProtocolError("TIME_SYNC needs 16 bytes")
    return TimeSyncReply(*struct.unpack_from("<IIQ", payload))


# --- AUX ---------------------------------------------------------------------

def parse_aux(payload: bytes, samples_per_packet: int) -> List[List[Optional[int]]]:
    """Decode an AUX message into ``samples_per_packet`` rows of 28 aux values
    (index 0, the trigger, is never set here; ``None`` = not written).

    Layout: 5 records of 20 bytes, each 4 sub-records of
    ``<tag u8><4 data bytes>``. The tag is taken from record 0, the data from
    record ``sample * 5 // samples_per_packet``."""
    if len(payload) < AUX_SIZE:
        raise ProtocolError("AUX needs 100 bytes")
    rows: List[List[Optional[int]]] = [[None] * AUX_CHANNELS for _ in range(samples_per_packet)]
    for sub in range(0, 20, 5):
        tag = payload[sub]
        for s, row in enumerate(rows):
            r = (s * 5) // samples_per_packet * 20 + sub
            b = payload[r + 1:r + 5]
            if tag == AuxTag.DC:
                row[1:5] = list(b)
            elif tag == AuxTag.PRESSURE_FLOW:
                row[17] = b[0] | b[1] << 8
                row[18] = b[2] | b[3] << 8
            elif tag == AuxTag.OXIMETER:
                st = b[0]
                if st & 0xF0 == 0xF0:
                    row[25] = OxStatus.GOOD
                elif st & 0x10:
                    row[25] = OxStatus.MARGINAL
                elif st & 0x08:
                    row[25] = OxStatus.POOR
                else:
                    row[25] = OxStatus.OFF
                pulse = b[1] | b[2] << 8
                row[26] = 0 if pulse > 0x1FE else pulse
                row[27] = 0 if b[3] > 0x7E else b[3]
    return rows


def build_aux(records: Sequence[Sequence[Tuple[int, bytes]]]) -> bytes:
    """Simulator helper: up to 5 records, each up to 4 ``(tag, 4 bytes)``."""
    out = bytearray(AUX_SIZE)
    for r, subs in enumerate(records[:5]):
        for i, (tag, data) in enumerate(subs[:4]):
            o = r * 20 + i * 5
            out[o] = tag
            out[o + 1:o + 5] = bytes(data[:4]).ljust(4, b"\0")
    return bytes(out)


def oximeter_record(status_bits: int, pulse: int, spo2: int) -> Tuple[int, bytes]:
    """Build an auxiliary record with oximeter values."""
    return AuxTag.OXIMETER, bytes([status_bits & 0xFF, pulse & 0xFF, (pulse >> 8) & 0xFF, spo2 & 0xFF])


# --- DATA --------------------------------------------------------------------

@dataclass
class RawPacket:
    """A DATA payload before calibration.

    ``raw[amp][sample]`` holds the 70 channel counts, ``status[amp][sample]``
    the status word (byte 0 trigger, byte 1 inverted digital inputs, byte 2
    headbox button), ``counters[amp][sample]`` the per-block sample counter
    (raw format) or ``counter + sample`` (compressed format, which only sends
    one counter per packet)."""
    counter: int
    raw: List[List[List[int]]]
    status: List[List[int]]
    counters: List[List[int]]
    compressed: bool = False

    @property
    def n_amplifiers(self) -> int:
        """Number of amplifiers in the packet."""
        return len(self.raw)

    @property
    def n_samples(self) -> int:
        """Number of samples in the packet."""
        return len(self.raw[0]) if self.raw else 0


def decode_raw(payload: bytes, n_amplifiers: int, samples_per_packet: int) -> RawPacket:
    """Uncompressed DATA: int32 words laid out
    ``[amp][sample][72]`` = counter, 70 channels, status."""
    need = n_amplifiers * samples_per_packet * BLOCK_WORDS
    if len(payload) < need * 4:
        raise ProtocolError(f"raw DATA needs {need * 4} bytes, got {len(payload)}")
    w = struct.unpack_from(f"<{need}i", payload)
    raw, status, counters = [], [], []
    for a in range(n_amplifiers):
        ra, sa, ca = [], [], []
        for s in range(samples_per_packet):
            o = (a * samples_per_packet + s) * BLOCK_WORDS
            ca.append(w[o] & 0xFFFFFFFF)
            ra.append(list(w[o + 1:o + 1 + CHANNELS_PER_AMP]))
            sa.append(w[o + 71] & 0xFFFFFFFF)
        raw.append(ra)
        status.append(sa)
        counters.append(ca)
    return RawPacket(counters[0][0] if n_amplifiers else 0, raw, status, counters, False)


def encode_raw(counter: int, raw: Sequence[Sequence[Sequence[int]]], status: Sequence[Sequence[int]],
               words_per_packet: Optional[int] = None) -> bytes:
    """Inverse of :func:`decode_raw`; block counters are ``counter + sample``."""
    words = []
    for a, amp in enumerate(raw):
        for s, chans in enumerate(amp):
            words.append((counter + s) & 0xFFFFFFFF)
            words.extend(v & 0xFFFFFFFF for v in chans)
            words.append(status[a][s] & 0xFFFFFFFF)
    if words_per_packet is not None:
        words.extend([0] * (words_per_packet - len(words)))
    return struct.pack(f"<{len(words)}I", *words)


def decode_compressed(payload: bytes, n_amplifiers: int, samples_per_packet: int) -> RawPacket:
    """Delta-compressed DATA.

    ``<u32 counter>`` then, for each amplifier and each of the 71 values
    (70 channels + status): a u32 first sample, then ``samples-1`` int16
    deltas where ``value = previous - delta``; the delta -32768 is an escape
    followed by an unaligned 32-bit absolute value."""
    if len(payload) < 4:
        raise ProtocolError("compressed DATA too short")
    counter, = struct.unpack_from("<I", payload)
    pos = 4
    raw = [[[0] * CHANNELS_PER_AMP for _ in range(samples_per_packet)] for _ in range(n_amplifiers)]
    status = [[0] * samples_per_packet for _ in range(n_amplifiers)]
    unpack_i = struct.Struct("<i").unpack_from
    unpack_h = struct.Struct("<h").unpack_from
    try:
        for a in range(n_amplifiers):
            ra, sa = raw[a], status[a]
            for ch in range(COMPRESSED_VALUES):
                v, = unpack_i(payload, pos)
                pos += 4
                if ch < CHANNELS_PER_AMP:
                    ra[0][ch] = v
                else:
                    sa[0] = v & 0xFFFFFFFF
                for s in range(1, samples_per_packet):
                    d, = unpack_h(payload, pos)
                    if d == DELTA_ESCAPE:
                        v, = unpack_i(payload, pos + 2)
                        pos += 6
                    else:
                        v = ((v - d + 0x80000000) & 0xFFFFFFFF) - 0x80000000
                        pos += 2
                    if ch < CHANNELS_PER_AMP:
                        ra[s][ch] = v
                    else:
                        sa[s] = v & 0xFFFFFFFF
    except struct.error as exc:
        raise ProtocolError(f"compressed DATA truncated at byte {pos}") from exc
    counters = [[(counter + s) & 0xFFFFFFFF for s in range(samples_per_packet)] for _ in range(n_amplifiers)]
    return RawPacket(counter, raw, status, counters, True)


def encode_compressed(counter: int, raw: Sequence[Sequence[Sequence[int]]],
                      status: Sequence[Sequence[int]]) -> bytes:
    """Inverse of :func:`decode_compressed` (used by the simulator)."""
    out = bytearray(struct.pack("<I", counter & 0xFFFFFFFF))
    pack_i, pack_h = struct.Struct("<i").pack, struct.Struct("<h").pack
    for a, amp in enumerate(raw):
        n = len(amp)
        for ch in range(COMPRESSED_VALUES):
            if ch < CHANNELS_PER_AMP:
                col = [amp[s][ch] for s in range(n)]
            else:
                col = [((status[a][s] + 0x80000000) & 0xFFFFFFFF) - 0x80000000 for s in range(n)]
            prev = col[0]
            out += pack_i(prev)
            for v in col[1:]:
                d = prev - v
                if -0x7FFF <= d <= 0x7FFF:
                    out += pack_h(d)
                else:
                    out += pack_h(DELTA_ESCAPE) + pack_i(v)
                prev = v
    return bytes(out)


# --- calibration / impedance helpers -----------------------------------------

def calibrate(raw: int, gain: float, offset: float) -> int:
    """``(raw - offset) * gain`` truncated toward zero."""
    return int((raw - offset) * gain)


def status_trigger(status: int) -> int:
    """Return the trigger code from a status word."""
    return status & 0xFF


def status_inputs(status: int) -> int:
    """Digital inputs 1..8 as bits 0..7 (the wire byte is inverted)."""
    return 0xFF - ((status >> 8) & 0xFF)


def status_button(status: int) -> int:
    """Return the buttons from a status word."""
    return (status >> 16) & 0xFF


def trigger_word(status: int) -> int:
    """Value of the Trigger channel (aux 0)."""
    return (0xFF - ((status & 0xFF00) >> 8)) * 0x100 | (status & 0xFF)


def impedance_kohm(peak_to_peak_uv: float, new_digital_board: bool = False) -> float:
    """Electrode impedance from the peak-to-peak test-signal amplitude over one
    DATA packet. Negative results are clamped to 0."""
    p = peak_to_peak_uv
    if new_digital_board:
        z = ((43.6e6 - p * 10010.0) / (p - 4.36e6) + 9.1) * 1.11
    else:
        z = ((20.0e6 - p * 10010.0) / (p - 2.0e6) + 0.4) * 1.1
    return z if z > 0 else 0.0


def impedance_led_mask(bad_channels: Iterable[int]) -> bytes:
    """9-byte mask for :func:`cmd_impedance_leds` from amplifier channel
    numbers 0..69 whose impedance is >= the threshold. Channels 0..63 map to
    byte ``8 - ch // 8`` bit ``ch % 8``; 64..69 to byte 0 bit ``(ch % 4) * 2``
    (so 68/69 share bits with 64/65)."""
    m = bytearray(9)
    for ch in bad_channels:
        if ch < 64:
            m[8 - ch // 8] |= 1 << (ch % 8)
        elif ch < CHANNELS_PER_AMP:
            m[0] |= 1 << ((ch % 4) * 2)
    return bytes(m)


def threshold_code(index: int) -> int:
    """Return the code of an impedance threshold for the LED command."""
    return IMPEDANCE_THRESHOLD_CODES[index] if 0 <= index < len(IMPEDANCE_THRESHOLD_CODES) else 0x08


def choose_master_rate(rates: Iterable[int], compressed: bool = False) -> int:
    """Start at 5000 Hz and step by the highest channel rate until
    every enabled rate divides it; give up at 10 kHz. Compressed mode is
    always 10 kHz."""
    rates = [r for r in rates if r > 0]
    if compressed or not rates:
        return 10000
    step = max(rates)
    m = 5000
    while m <= 10000:
        if all(m % r == 0 for r in rates):
            return m
        m += step
    return 10000


# --- discovery beacon / config record ----------------------------------------

_BEACON = struct.Struct("<7I128sIII")


@dataclass
class Beacon:
    """0xa8-byte record multicast by the device to 234.0.0.1:5813 and sent back,
    modified, to 234.0.0.1:5814.

    IP fields hold ``inet_addr`` values (network byte order in memory)."""
    command: int = 0          # +0x00 likely 0 in beacons; BeaconCommand in requests
    word1: int = 0            # +0x04 meaning unknown
    serial: int = 0           # +0x08 list key, shown as 'Serial Number'
    dhcp: int = 0             # +0x0c 'DHCP Assigned'; PIN for SET_OPTIONS
    ip: str = "0.0.0.0"       # +0x10 (option flags for SET_OPTIONS)
    netmask: str = "0.0.0.0"  # +0x14
    gateway: str = "0.0.0.0"  # +0x18
    name: str = ""            # +0x1c UTF-16LE, 64 chars
    options: int = 0          # +0x9c option flags | PIN; new serial in SET_NETWORK_AND_SERIAL
    firmware: int = 0         # +0xa0 SET_OPTIONS needs >= 0x107
    word_a4: int = 0          # +0xa4 meaning unknown
    source: Tuple[str, int] = ("0.0.0.0", 0)

    @property
    def address(self) -> str:
        """Address of the amplifier, or of the sender if it has none yet."""
        return self.ip if self.ip != "0.0.0.0" else self.source[0]

    @property
    def option_flags(self) -> OptionFlags:
        """Option flags that are set."""
        return OptionFlags(self.options & 0xF0000)

    @property
    def pin(self) -> int:
        """Access code."""
        return self.options & 0xFFFF

    def encode(self) -> bytes:
        """Return the beacon as bytes."""
        name = self.name.encode("utf-16le")[:126].ljust(128, b"\0")
        return _BEACON.pack(self.command, self.word1, self.serial, self.dhcp,
                            _ip(self.ip), _ip(self.netmask), _ip(self.gateway), name,
                            self.options, self.firmware, self.word_a4)


def _ip(v) -> int:
    """Return an address as a number."""
    return v if isinstance(v, int) else ip_to_u32(v)


def parse_beacon(data: bytes, source: Tuple[str, int] = ("0.0.0.0", 0)) -> Beacon:
    """Decode a beacon."""
    if len(data) < BEACON_SIZE:
        raise ProtocolError(f"beacon needs {BEACON_SIZE} bytes, got {len(data)}")
    c, w1, serial, dhcp, ip, mask, gw, name, opts, fw, a4 = _BEACON.unpack_from(data)
    return Beacon(c, w1, serial, dhcp, u32_to_ip(ip), u32_to_ip(mask), u32_to_ip(gw),
                  _wstr(name), opts, fw, a4, source)


def build_network_request(beacon: Beacon, ip: Optional[str] = None, netmask: Optional[str] = None,
                          gateway: Optional[str] = None, dhcp: Optional[bool] = None,
                          name: Optional[str] = None, new_serial: Optional[int] = None) -> bytes:
    """Network change request: the beacon record with edited fields, command 1 (or 3 when the serial
    changes). The device restarts after applying it."""
    b = Beacon(**{k: getattr(beacon, k) for k in beacon.__dataclass_fields__})
    b.command = BeaconCommand.SET_NETWORK
    b.options = 0
    if ip is not None:
        b.ip = ip
    if netmask is not None:
        b.netmask = netmask
    if gateway is not None:
        b.gateway = gateway
    if dhcp is not None:
        b.dhcp = int(dhcp)
    if name is not None:
        b.name = name[:63]
    if new_serial is not None and new_serial != beacon.serial:
        b.command = BeaconCommand.SET_NETWORK_AND_SERIAL
        b.options = new_serial
    return b.encode()


def build_options_request(beacon: Beacon, flags: int, pin: int = 0) -> bytes:
    """Option change request: command 4 with the
    flags in the +0x10 slot and the PIN in +0x0c."""
    raw = bytearray(beacon.encode())
    struct.pack_into("<I", raw, 0x00, BeaconCommand.SET_OPTIONS)
    struct.pack_into("<I", raw, 0x0C, pin & 0xFFFF)
    struct.pack_into("<I", raw, 0x10, flags & 0xF0000)
    return bytes(raw)
