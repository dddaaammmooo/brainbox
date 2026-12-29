"""NuAmps packet encoding/decoding (pure functions, no I/O).

Every packet in both directions on the two bulk pipes has the same frame::

    0xAA  <type u8>  <len u8>  <payload: len bytes>  0x55

so a packet is ``len + 4`` bytes long. On the device->host side the length byte of
type 0x08 is ignored and taken as 1. Multi-byte sample values are big-endian;
fields of the info block are little-endian.
"""

import struct
from dataclasses import dataclass, field
from typing import Iterator, List, Optional, Sequence, Tuple

from .constants import (CAL_OFFSET_BITS, CAL_REFERENCE_BITS, EOF, INFO_BLOCK_SIZE, INFO_OFF_CALIBRATION,
                        INFO_OFF_MODEL, INFO_OFF_PRODUCTION, INFO_OFF_SERIAL, LCD_BLANK, LCD_CHARMAP,
                        LCD_WIDTH, NUM_CHANNELS, OVERHEAD, RATE_CODE_1000HZ, SAMPLE_INVALID,
                        SAMPLE_PAYLOAD_LEN, SOF, STATUS_SYNC1_N, STATUS_SYNC2_N, TRIGGER_RESTORE_WINDOW,
                        AnalogMode, Cmd, Model, Rx)


class ProtocolError(ValueError):
    """Bytes did not match the expected NuAmps layout."""


# --- framing ----------------------------------------------------------------------

def build_packet(ptype: int, payload: bytes = b"") -> bytes:
    """Build a packet of the given type."""
    if len(payload) > 0xFF:
        raise ValueError("payload is at most 255 bytes")
    return bytes((SOF, ptype & 0xFF, len(payload))) + bytes(payload) + bytes((EOF,))


def payload_length(ptype: int, length_byte: int) -> int:
    """Device->host type 0x08 packets always carry one payload byte, whatever the length byte says."""
    return 1 if ptype == Rx.LCD else length_byte


@dataclass
class Packet:
    """One packet as received."""
    type: int
    payload: bytes
    raw: bytes = field(repr=False, default=b"")

    @property
    def terminated(self) -> bool:
        """True if the byte after the payload is 0x55 (worth checking for trigger packets)."""
        return bool(self.raw) and self.raw[-1] == EOF


class PacketParser:
    """Reassembles packets from bulk-IN reads of any size.

    Bytes before an 0xAA are skipped, the frame size comes from the length byte, and a
    frame split across reads is completed from the next read. The trailing 0x55 is not
    validated here (see :attr:`Packet.terminated`).
    """

    def __init__(self, from_device: bool = True) -> None:
        """*from_device* applies the receive-side rule for type 0x08; set it to False
        to parse host->device traffic, where LCD_TEXT carries 16 bytes."""
        self._buf = bytearray()
        self.from_device = from_device
        self.skipped = 0     # bytes discarded while hunting for 0xAA

    def feed(self, data: bytes) -> List[Packet]:
        """Accept received bytes and return the complete packets, skipping damaged data."""
        self._buf += data
        out: List[Packet] = []
        buf = self._buf
        while True:
            start = buf.find(SOF)
            if start < 0:
                self.skipped += len(buf)
                buf.clear()
                break
            if start:
                self.skipped += start
                del buf[:start]
            if len(buf) < 3:
                break
            n = (payload_length(buf[1], buf[2]) if self.from_device else buf[2]) + OVERHEAD
            if len(buf) < n:
                break
            raw = bytes(buf[:n])
            del buf[:n]
            out.append(Packet(raw[1], raw[3:n - 1], raw))
        return out

    def reset(self) -> None:
        """Forget incomplete data."""
        self._buf.clear()

    @property
    def pending(self) -> int:
        """Number of bytes that wait for the rest of their packet."""
        return len(self._buf)


def iter_packets(data: bytes, from_device: bool = True) -> Iterator[Packet]:
    """Parse a complete byte string (convenience for tests / captures)."""
    yield from PacketParser(from_device).feed(data)


# --- host -> device commands --------------------------------------------------------

def cmd_stop() -> bytes:
    """AA 03 00 55."""
    return build_packet(Cmd.STOP)


def cmd_start() -> bytes:
    """AA 02 00 55, last packet of the start sequence."""
    return build_packet(Cmd.START)


def cmd_set_rate(code: int = RATE_CODE_1000HZ) -> bytes:
    """AA 01 01 <code> 55. Known values: 3 (prelude) and 4 (1000 Hz)."""
    return build_packet(Cmd.SET_RATE, bytes((code & 0xFF,)))


def cmd_unknown_0b(value: int = 0) -> bytes:
    """AA 0B 01 00 55, purpose unknown; sent once during start."""
    return build_packet(Cmd.UNKNOWN_0B, bytes((value & 0xFF,)))


def cmd_set_trigger_mode(mode: int) -> bytes:
    """AA 05 01 <mode> 55; 3 = trigger channel on, 4 = off."""
    return build_packet(Cmd.SET_TRIGGER_MODE, bytes((mode & 0xFF,)))


def cmd_analog_mode(mode: int) -> bytes:
    """AA 0A 02 <a> <b> 55 for AnalogMode 0..3: (C9, 0x80|mode) for impedance, (00, 00) for NORMAL."""
    if mode == AnalogMode.NORMAL:
        return build_packet(Cmd.ANALOG_MODE, b"\x00\x00")
    return build_packet(Cmd.ANALOG_MODE, bytes((0xC9, (mode | 0x80) & 0xFF)))


def cmd_acquisition_mode() -> bytes:
    """AA 0A 02 80 80 55, sent by the start sequence."""
    return build_packet(Cmd.ANALOG_MODE, b"\x80\x80")


def cmd_read_info(offset: int, count: int) -> bytes:
    """AA 0D 02 <offset> <count> 55. (0, 0) asks for the hardware/firmware bytes."""
    return build_packet(Cmd.READ_INFO, bytes((offset & 0xFF, count & 0xFF)))


def encode_lcd_text(text: str, center: bool = True) -> bytes:
    """16 display bytes (blank-filled, optionally centred)."""
    raw = text.encode("ascii", "replace")[:LCD_WIDTH]
    cells = bytearray([LCD_BLANK] * LCD_WIDTH)
    start = (LCD_WIDTH - len(raw)) // 2 if center and len(raw) < LCD_WIDTH else 0
    for i, ch in enumerate(raw):
        cells[start + i] = LCD_CHARMAP[ch] if ch < 0x80 else LCD_BLANK
    return bytes(cells)


def cmd_lcd_text(text: str, center: bool = True) -> bytes:
    """AA 08 10 <16 bytes> 55 (20 bytes)."""
    return build_packet(Cmd.LCD_TEXT, encode_lcd_text(text, center))


# --- samples ------------------------------------------------------------------------

def decode_raw24(b0: int, b1: int, b2: int) -> int:
    """Big-endian 24-bit two's complement."""
    v = (b0 << 16) | (b1 << 8) | b2
    return v - (1 << 24) if v & 0x800000 else v


def encode_raw24(value: int) -> bytes:
    """Encode a signed 24-bit number."""
    if not -(1 << 23) <= value < (1 << 23):
        raise ValueError("value out of 24-bit range")
    return (value & 0xFFFFFF).to_bytes(3, "big")


def make_raw24(adc22: int, invalid: bool = False, bit1: int = 0) -> int:
    """Compose the 24-bit word: 22-bit ADC value in bits 23..2, bit 1 unknown, bit 0 = invalid."""
    return (adc22 << 2) | ((bit1 & 1) << 1) | int(invalid)


@dataclass
class SamplePacket:
    """One type-0x04 packet = one sample of all 40 channels, in wire order."""
    raw: Tuple[int, ...]       # signed 24-bit words; bit 0 set = invalid, value = raw >> 2
    status: int                # payload[120]; bits 0x40/0x10 are active-low SYNC1/SYNC2
    counter: int               # payload[121]; increments by one per sample, mod 256

    @property
    def sync_trigger(self) -> int:
        """Trigger bits contributed by the status byte."""
        t = 0
        if not self.status & STATUS_SYNC1_N:
            t |= 1
        if not self.status & STATUS_SYNC2_N:
            t |= 2
        return t

    def adc(self, ch: int) -> Optional[int]:
        """22-bit ADC value of wire channel *ch*, or None if flagged invalid."""
        r = self.raw[ch]
        return None if r & 1 else r >> 2


def decode_sample_packet(payload: bytes) -> SamplePacket:
    """Decode the payload of a sample packet."""
    if len(payload) != SAMPLE_PAYLOAD_LEN:
        raise ProtocolError(f"sample payload is {len(payload)} bytes, expected {SAMPLE_PAYLOAD_LEN}")
    raw = tuple(decode_raw24(payload[i], payload[i + 1], payload[i + 2]) for i in range(0, 3 * NUM_CHANNELS, 3))
    return SamplePacket(raw, payload[120], payload[121])


def encode_sample_packet(raw: Sequence[int], status: int = 0xFF, counter: int = 0) -> bytes:
    """Build a sample packet, for the simulator."""
    if len(raw) != NUM_CHANNELS:
        raise ValueError(f"need {NUM_CHANNELS} channels")
    body = b"".join(encode_raw24(v) for v in raw) + bytes((status & 0xFF, counter & 0xFF))
    return build_packet(Rx.SAMPLES, body)


# --- trigger packets ----------------------------------------------------------------

@dataclass
class TriggerPacket:
    """Changes on the trigger port."""
    data: bytes        # trigger-port bytes (see TriggerDecoder)
    counter: int       # sample counter the bytes belong to


def decode_trigger_packet(payload: bytes) -> TriggerPacket:
    """Payload = (len-1) trigger bytes + counter byte (len >= 2)."""
    if len(payload) < 2:
        raise ProtocolError("trigger payload shorter than 2 bytes")
    return TriggerPacket(bytes(payload[:-1]), payload[-1])


def encode_trigger_packet(data: bytes, counter: int) -> bytes:
    """Build a trigger packet, for the simulator."""
    return build_packet(Rx.TRIGGER, bytes(data) + bytes((counter & 0xFF,)))


def stim_bytes(code: int, response_nibble: int = 0xF) -> bytes:
    """Encode an 8-bit stim code as :class:`TriggerDecoder` expects it: a 00xxxxxx byte carrying
    bits 0..5 followed by a 01xxxxxx byte carrying bit 6 (in its bit 5) and bit 7 (in its
    bit 0); bits 1..4 of the second byte are the (active-low) response pad."""
    lo = code & 0x3F
    hi = 0x40 | ((code >> 1) & 0x20) | ((code >> 7) & 0x01) | ((response_nibble & 0xF) << 1)
    return bytes((lo, hi))


class TriggerDecoder:
    """Stateful decoder for trigger-port bytes.

    Bytes are evaluated one step late: each byte completes the previous one. A byte with
    top bits 00 holds stim bits 0..5; if the next byte has top bits 01 its bits 5 and 0 add
    0x40 and 0x80. Any byte with top bits != 00 contributes the response nibble
    ``0xF0 | (b >> 1) & 0xF`` (placed in bits 8..15 of the trigger word) unless it is
    0xF0 or 0xFF. A stim code is emitted only if it differs from one of the last two codes.
    A code that drops to 0 for one byte and comes back within 0x8f samples is "restored".

    :meth:`feed` returns ``(sample_index, or_mask)`` pairs to OR into the trigger channel.
    """

    _HIGH = {0x00: 0x00, 0x20: 0x40, 0x01: 0x80, 0x21: 0xC0}

    def __init__(self) -> None:
        """Start without a previous byte."""
        self.reset()

    def reset(self) -> None:
        """Forget the previous bytes."""
        self._prev: Optional[Tuple[int, int]] = None   # (byte, sample index)
        self._last = (0, 0)       # (code, index) at this+0x370
        self._before = (0, 0)     # (code, index) at this+0x380
        self._restored = False
        self.restored = 0

    def feed(self, byte: int, index: int) -> List[Tuple[int, int]]:
        """Accept one byte of the trigger port and return complete codes with their sample."""
        out: List[Tuple[int, int]] = []
        if self._prev is not None:
            pb, pidx = self._prev
            if pb >> 6 == 0:
                code = pb
                if byte >> 6 == 1:
                    code = (code + self._HIGH[byte & 0x21]) & 0xFF
                restored = False
                if code == 0 and self._last[0] == 0 and self._before[0] != 0 and not self._restored:
                    if 0 <= pidx - self._before[1] <= TRIGGER_RESTORE_WINDOW:
                        code = self._before[0]
                        pidx = max(pidx - 3, 0)
                        restored = True
                        self.restored += 1
                self._restored = restored
                if code and (code != self._last[0] or code != self._before[0]):
                    out.append((pidx, code))
                self._before = self._last
                self._last = (0 if restored else code, pidx)
            else:
                resp = 0xF0 | ((pb >> 1) & 0x0F)
                if resp not in (0xF0, 0xFF):
                    out.append((pidx, resp << 8))
        self._prev = (byte & 0xFF, index)
        return out


# --- info block ---------------------------------------------------------------------

@dataclass
class InfoReply:
    """Type-0x0D payload: two header bytes then data. For a chunk request the header bytes
    echo (offset, count); for the (0, 0) probe they are (hardware, firmware)."""
    b0: int
    b1: int
    data: bytes


def decode_info_reply(payload: bytes) -> InfoReply:
    """Decode the payload of an info reply."""
    if len(payload) < 2:
        raise ProtocolError("info reply shorter than 2 bytes")
    return InfoReply(payload[0], payload[1], bytes(payload[2:]))


def encode_info_reply(b0: int, b1: int, data: bytes = b"") -> bytes:
    """Build an info reply, for the simulator."""
    return build_packet(Rx.INFO, bytes((b0 & 0xFF, b1 & 0xFF)) + bytes(data))


def _read_bits(block: bytes, pos: int, n: int) -> int:
    """LSB-first bit extraction with sign extension from bit n-1."""
    v = 0
    for i in range(n):
        bit = pos + i
        if block[bit >> 3] >> (bit & 7) & 1:
            v |= 1 << i
    if v & (1 << (n - 1)):
        v -= 1 << n
    return v


def _write_bits(block: bytearray, pos: int, n: int, value: int) -> None:
    """Write a number into a bit field."""
    value &= (1 << n) - 1
    for i in range(n):
        bit = pos + i
        if value >> i & 1:
            block[bit >> 3] |= 1 << (bit & 7)
        else:
            block[bit >> 3] &= ~(1 << (bit & 7)) & 0xFF


@dataclass
class Calibration:
    """Per-channel factory calibration from the info block.

    ``offsets``/``references`` are already shifted left by 2 (stored value << 2).
    A sample is corrected as ``round((raw >> 2 - offset[ch]) * gain[ch])`` where
    ``gain[ch] = (ref[0] - off[0]) / (ref[ch] - off[ch])`` (0 if the span is 0), i.e. all
    channels are normalised to channel 0.
    """
    offsets: Tuple[int, ...]
    references: Tuple[int, ...]

    @property
    def gains(self) -> Tuple[float, ...]:
        """Gain of each channel relative to the first."""
        span0 = self.references[0] - self.offsets[0]
        out = []
        for off, ref in zip(self.offsets, self.references):
            out.append(0.0 if ref == off else span0 / (ref - off))
        return tuple(out)

    @classmethod
    def identity(cls) -> "Calibration":
        """Return a calibration that changes nothing."""
        return cls((0,) * NUM_CHANNELS, (4,) * NUM_CHANNELS)


def round_half_away(x: float) -> int:
    """Add/subtract 0.5 then truncate toward zero."""
    return int(x + 0.5) if x >= 0 else int(x - 0.5)


def calibrate_sample(pkt: SamplePacket, cal: Calibration, gains: Optional[Sequence[float]] = None) -> List[int]:
    """Corrected counts per wire channel, SAMPLE_INVALID where bit 0 was set."""
    g = gains if gains is not None else cal.gains
    out = []
    for ch, r in enumerate(pkt.raw):
        if r & 1:
            out.append(SAMPLE_INVALID)
        else:
            out.append(round_half_away(((r >> 2) - cal.offsets[ch]) * g[ch]))
    return out


def parse_calibration(block: bytes) -> Calibration:
    """Read the calibration from the info block."""
    if len(block) < INFO_BLOCK_SIZE:
        raise ProtocolError("info block too short")
    pos = INFO_OFF_CALIBRATION * 8
    offs, refs = [], []
    for _ in range(NUM_CHANNELS):
        offs.append(_read_bits(block, pos, CAL_OFFSET_BITS) << 2)
        pos += CAL_OFFSET_BITS
        refs.append(_read_bits(block, pos, CAL_REFERENCE_BITS) << 2)
        pos += CAL_REFERENCE_BITS
    return Calibration(tuple(offs), tuple(refs))


def encode_calibration(block: bytearray, offsets: Sequence[int], references: Sequence[int]) -> None:
    """Inverse of parse_calibration; values are given unshifted (as stored on the device)."""
    pos = INFO_OFF_CALIBRATION * 8
    for off, ref in zip(offsets, references):
        _write_bits(block, pos, CAL_OFFSET_BITS, off)
        pos += CAL_OFFSET_BITS
        _write_bits(block, pos, CAL_REFERENCE_BITS, ref)
        pos += CAL_REFERENCE_BITS


@dataclass
class DeviceInfo:
    """Identity from the info probe and info block."""
    hardware: int            # first byte of the (0,0) probe reply
    firmware_byte: int       # second byte: major in the high nibble, minor in the low nibble
    block: bytes = field(repr=False)

    @property
    def firmware(self) -> Tuple[int, int]:
        """Major and minor firmware version."""
        return self.firmware_byte >> 4, self.firmware_byte & 0xF

    @property
    def model(self) -> int:
        """Model number."""
        return struct.unpack_from("<H", self.block, INFO_OFF_MODEL)[0]

    @property
    def model_name(self) -> str:
        """Name of the model."""
        return "ScanLT" if self.model == Model.SCANLT else "NuAmps"

    @property
    def serial(self) -> int:
        """Serial number."""
        return struct.unpack_from("<H", self.block, INFO_OFF_SERIAL)[0]

    @property
    def production(self) -> Tuple[int, int]:
        """(month 0..11, year) from the months-since-2000 byte."""
        v = self.block[INFO_OFF_PRODUCTION]
        return v % 12, 2000 + v // 12

    @property
    def calibration(self) -> Calibration:
        """Calibration stored in the device."""
        return parse_calibration(self.block)

    def describe(self) -> str:
        """Return a line that describes the device."""
        m, y = self.production
        fw = self.firmware
        return (f"{self.model_name}({self.model:4d}), SN: {self.serial}, Production: {m}-{y}, "
                f"Firmware: {fw[0]}.{fw[1]}, Hardware: {self.hardware}")


def build_info_block(model: int = Model.NUAMPS, serial: int = 0, production: int = 0,
                     offsets: Optional[Sequence[int]] = None, references: Optional[Sequence[int]] = None) -> bytes:
    """Synthesise a 256-byte info block (for simulators/tests)."""
    block = bytearray(INFO_BLOCK_SIZE)
    struct.pack_into("<H", block, INFO_OFF_MODEL, model)
    struct.pack_into("<H", block, INFO_OFF_SERIAL, serial)
    block[INFO_OFF_PRODUCTION] = production & 0xFF
    encode_calibration(block, offsets or [0] * NUM_CHANNELS, references or [1] * NUM_CHANNELS)
    return bytes(block)
