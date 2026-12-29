"""SynAmps packet encoding/decoding (pure functions, no I/O).

Host -> amp: one 512-byte bulk OUT per command on pipe 1. Byte 0 is the number of
meaningful bytes for every register-style command ("04 00 0a 00",
the 58-byte setup, ...); the rest of the 512 bytes is zero. Two bulk payload packets
(0x05 0x41 page write, 0x81 0x40 waveform upload) use other values in byte 0.

Amp -> host: a continuous stream of little-endian 32-bit words on pipe 3. Each
sample point is ``[counter][slot first..end-1][status?]``; the counter starts at 1
after a setup and increments by one per point.

Configuration lives in an EEPROM read/written with vendor request 0xA9.
"""

import math
import struct
import sys
from array import array
from dataclasses import dataclass, field
from typing import Iterable, List, Optional, Sequence, Tuple

from .constants import (ADC_UV_PER_LSB, CALIBRATION_SLOTS, CUSTOM_MASK_MODES, DESCRIPTION_SIZE,
                        EEPROM_HEADER, EEPROM_IMAGE_SIZE, EXCITATION_SCALE, FLUSH_BEGIN,
                        HARDWARE_BASE_RATE, HIGH_LEVEL_GAIN_DIVISOR, HIGH_LEVEL_SLOTS,
                        IMPEDANCE_GROUP_MASKS, IMPEDANCE_RT, IMPEDANCE_STD, IMPEDANCE_TONE_HZ,
                        IMPEDANCE_TONE_STEP_HZ, MASK_BYTE1_DEFAULT, MASK_IMPEDANCE_ALL, MASK_LENGTH,
                        OPTION_FULL_64, PACKET_SIZE, PRE_SETUP, RATE_CODE_DEFAULT, RATE_CODES,
                        SETUP_LENGTH, SLOTS_PER_HEADBOX, STATUS_DEBLOCK_BIT, VENDOR_INDEX,
                        VENDOR_RESERVED_BITS, WAVEFORM_DEFAULT_AMPLITUDE, WAVEFORM_FULL_SCALE,
                        WAVEFORM_OFFSET, WAVEFORM_PACKETS, WAVEFORM_POINTS, WAVEFORM_SCALE,
                        AmpMode, ControlOp)


class ProtocolError(ValueError):
    """Bytes did not match the expected SynAmps layout."""


class SequenceError(ProtocolError):
    """Sample counter discontinuity ("Incorrect data counter on Headbox %d")."""

    def __init__(self, headbox: int, expected: int, received: int, point: int):
        """Keep where the gap was found."""
        super().__init__(f"headbox {headbox}: expected counter {expected}, received {received} (point {point})")
        self.headbox, self.expected, self.received, self.point = headbox, expected, received, point


def _f32(x: float) -> float:
    """Round a number to single precision."""
    return struct.unpack("<f", struct.pack("<f", x))[0]


def pad(packet: bytes) -> bytes:
    """Zero-pad to the 512-byte transfer every command uses."""
    if len(packet) > PACKET_SIZE:
        raise ValueError("command longer than 512 bytes")
    return bytes(packet) + bytes(PACKET_SIZE - len(packet))


# --- simple commands -------------------------------------------------------------

def cmd_control(op: int) -> bytes:
    """``04 00 op 00``: STOP 0x03, LOAD_WAVEFORM 0x05, START 0x0A, FIFO_POLL 0x0C."""
    return bytes((4, 0, op & 0xFF, 0))


def cmd_pre_setup() -> bytes:
    """Build the packet that comes before the setup."""
    return PRE_SETUP


def cmd_flush_begin() -> bytes:
    """Build the packet that starts to flush the headbox."""
    return FLUSH_BEGIN


def cmd_mask(mask: bytes) -> bytes:
    """``16 04 <20 bytes>``: electrode switch mask."""
    if len(mask) != MASK_LENGTH:
        raise ValueError("mask must be 20 bytes")
    return bytes((0x16, 0x04)) + bytes(mask)


def impedance_mask(mode: int, group: int) -> bytes:
    """Mask for (impedance mode, group); combinations outside the mode fall back to its first group."""
    allowed = {1: (0, 1, 2), 2: (3, 4)}.get(mode, (0, 1, 2, 3, 4))
    return IMPEDANCE_GROUP_MASKS[group if group in allowed else allowed[0]]


def mask_slot_bit(mask: bytes, slot: int, on: bool, low_bit: bool = False) -> bytes:
    """Set/clear one slot's switch bit (byte 19 - slot//4, bit 2*(slot%4)
    plus 1 unless *low_bit*). Only slots 0..63 are addressable."""
    if not 0 <= slot < 64:
        raise ValueError("slot must be 0..63")
    m = bytearray(mask)
    bit = 2 * (slot % 4) + (0 if low_bit else 1)
    if on:
        m[19 - slot // 4] |= 1 << bit
    else:
        m[19 - slot // 4] &= ~(1 << bit) & 0xFF
    return bytes(m)


def impedance_tone_word(freq_hz: float = IMPEDANCE_TONE_HZ) -> int:
    """Return the setting for the frequency of the impedance tone."""
    return int(_f32(freq_hz) / IMPEDANCE_TONE_STEP_HZ) & 0xFFFF


def cmd_impedance_tone(freq_hz: float = IMPEDANCE_TONE_HZ) -> bytes:
    """Impedance tone: ``0a 00 0d HI 00 0e LO 00 04 00``."""
    w = impedance_tone_word(freq_hz)
    return bytes((0x0A, 0x00, 0x0D, w >> 8, 0x00, 0x0E, w & 0xFF, 0x00, 0x04, 0x00))


def cmd_leds(threshold_index: int = -1, leds: bytes = bytes(9), opt_24: int = 0) -> bytes:
    """Headbox impedance LEDs: ``0c 05 flags <9 bytes>``.

    flags = round(2**threshold_index) << 1 (0 when *threshold_index* < 0), | 0x80 unless
    setup option +0x24 equals 1. *leds* comes from :func:`led_bitmap`."""
    if len(leds) != 9:
        raise ValueError("LED bitmap is 9 bytes")
    flags = (int(round(2.0 ** threshold_index)) << 1) & 0xFF if threshold_index >= 0 else 0
    if opt_24 != 1:
        flags |= 0x80
    return bytes((0x0C, 0x05, flags)) + bytes(leds)


def led_bitmap(unipolar: Iterable[int] = (), bipolar_g3: Iterable[int] = (),
               bipolar_g4: Iterable[int] = ()) -> bytes:
    """9-byte LED bitmap: byte 8 - slot//8, bit slot%8 for slots
    0..63; byte 0 holds bipolar LEDs, bit 2*(slot&3) (group 3) / +1 (group 4)."""
    b = bytearray(9)
    for s in unipolar:
        if not 0 <= s < 64:
            raise ValueError("unipolar slot must be 0..63")
        b[8 - s // 8] |= 1 << (s % 8)
    for s in bipolar_g3:
        b[0] |= 1 << (2 * (s & 3))
    for s in bipolar_g4:
        b[0] |= 1 << (2 * (s & 3) + 1)
    return bytes(b)


def cmd_headbox_page(address: int, data: bytes) -> bytes:
    """``05 41 addr_hi addr_lo 00 <256 bytes>``. Purpose unknown; not needed for
    acquisition, kept for completeness."""
    if len(data) != 256:
        raise ValueError("page data must be 256 bytes")
    return bytes((0x05, 0x41, (address >> 8) & 0xFF, address & 0xFF, 0x00)) + bytes(data)


# --- setup packet --------------------------------------------------------------------

def rate_code(rate: int) -> int:
    """Return the code of a sampling rate."""
    return RATE_CODES.get(rate, RATE_CODE_DEFAULT) & 0xFF


_RATE_BY_CODE = {code & 0xFF: rate for rate, code in RATE_CODES.items()}


@dataclass
class AmpSetup:
    """Per-headbox acquisition setup.

    Slots are 0..69 within the headbox; the amp streams the contiguous range
    ``first_slot .. end_slot-1`` regardless of which of them the user wants."""
    first_slot: int = 0
    end_slot: int = 70
    rate: int = 1000
    mode: int = AmpMode.NORMAL
    status_word: bool = True              # +0x18: append the trigger/status word to every point
    opt_24: int = 0                       # +0x24: toggles setup byte 18 (7/6); normally 0
    opt_2ac: bool = False                 # setup byte 20 (9/8)
    reg_43: int = 0                       # +0x43 (default 0)  -> setup byte 35 (0x11/0x10)
    reg_47: int = 1                       # +0x47 (default 1)  -> regs 0x14/0x15
    reg_4b: int = 10                      # +0x4b (default 10) -> regs 0x12/0x13
    excitation_volts: float = 0.0         # +0x3f HLEXCITATIONVOLTAGE (HL sensor supply)
    no_custom_mask: bool = False          # +0x37
    reference_test: bool = False          # +0x3b reference-channel test mode
    impedance_tone_hz: float = IMPEDANCE_TONE_HZ   # +0x1c
    test_amplitude: int = WAVEFORM_DEFAULT_AMPLITUDE  # +0x20

    def __post_init__(self):
        """Check the settings."""
        if not 0 <= self.first_slot < self.end_slot <= SLOTS_PER_HEADBOX:
            raise ValueError("need 0 <= first_slot < end_slot <= 70")

    @property
    def nslots(self) -> int:
        """Number of inputs in use."""
        return self.end_slot - self.first_slot

    @property
    def words_per_point(self) -> int:
        """Number of words that the headbox sends per sample."""
        return self.nslots + 1 + int(self.status_word)

    @property
    def hardware_rate(self) -> int:
        """Rate actually programmed: < 10 kHz is acquired at 10 kHz unless DIRECT_RATE."""
        if self.rate < HARDWARE_BASE_RATE and self.mode != AmpMode.DIRECT_RATE:
            return HARDWARE_BASE_RATE
        return self.rate

    @property
    def decimation(self) -> int:
        """Factor between the hardware rate and the requested rate."""
        return max(1, self.hardware_rate // self.rate)

    def mask(self) -> bytes:
        """Return the mask of the input switches."""
        m = bytearray(MASK_LENGTH)
        if self.mode in CUSTOM_MASK_MODES and not self.no_custom_mask:
            if self.excitation_volts != 0.0:
                m[0] = int(round(_f32(self.excitation_volts) * EXCITATION_SCALE)) & 0xFF
        elif not self.reference_test:
            m[:] = MASK_IMPEDANCE_ALL
        else:
            m[3] = 1
        m[1] = MASK_BYTE1_DEFAULT
        return bytes(m)


def encode_setup(s: AmpSetup) -> bytes:
    """The 58-byte setup packet."""
    p = bytearray(SETUP_LENGTH)
    p[0:8] = bytes((SETUP_LENGTH, 0x00, 0x06, 0x00, 0x0A, 0x00, 0x00, 0x02))
    p[8] = rate_code(s.hardware_rate)
    p[9:11] = b"\x00\x01"
    p[11] = s.first_slot
    p[12:14] = b"\x00\x01"
    p[14] = s.end_slot
    p[16] = 8 if s.status_word else 9
    p[18] = 6 if s.opt_24 else 7
    p[20] = 8 if s.opt_2ac else 9
    p[23], p[24] = 0x12, (s.reg_4b >> 8) & 0xFF
    p[26], p[27] = 0x13, s.reg_4b & 0xFF
    p[29], p[30] = 0x14, ~(s.reg_47 >> 8) & 0xFF
    p[32], p[33] = 0x15, s.reg_47 & 0xFF
    p[35] = 0x10 if s.reg_43 else 0x11
    p[37] = 0x04
    p[38:58] = s.mask()
    return bytes(p)


@dataclass
class SetupPacket:
    """What an amp can learn from a setup packet (used by the simulator)."""
    rate_code: int
    first_slot: int
    end_slot: int
    status_word: bool
    opt_24: bool
    opt_2ac: bool
    reg_4b: int
    reg_47: int
    reg_43_set: bool
    mask: bytes

    @property
    def hardware_rate(self) -> Optional[int]:
        """Sampling rate of the hardware, or ``None`` if unknown."""
        return _RATE_BY_CODE.get(self.rate_code)

    @property
    def nslots(self) -> int:
        """Number of inputs in use."""
        return self.end_slot - self.first_slot

    @property
    def words_per_point(self) -> int:
        """Number of words that the headbox sends per sample."""
        return self.nslots + 1 + int(self.status_word)


_SETUP_FIXED = {0: SETUP_LENGTH, 1: 0, 2: 6, 3: 0, 4: 0x0A, 5: 0, 6: 0, 7: 2, 9: 0, 10: 1, 12: 0, 13: 1,
                15: 0, 17: 0, 19: 0, 21: 0, 22: 0, 23: 0x12, 25: 0, 26: 0x13, 28: 0, 29: 0x14, 31: 0,
                32: 0x15, 34: 0, 36: 0, 37: 4}


def is_setup(packet: bytes) -> bool:
    """Tell whether a packet is a setup packet."""
    return len(packet) >= SETUP_LENGTH and all(packet[i] == v for i, v in _SETUP_FIXED.items())


def decode_setup(packet: bytes) -> SetupPacket:
    """Decode a setup packet."""
    if not is_setup(packet):
        raise ProtocolError("not a setup packet")
    p = packet
    return SetupPacket(rate_code=p[8], first_slot=p[11], end_slot=p[14], status_word=p[16] == 8,
                       opt_24=p[18] == 6, opt_2ac=p[20] == 8, reg_4b=(p[24] << 8) | p[27],
                       reg_47=((~p[30] & 0xFF) << 8) | p[33], reg_43_set=p[35] == 0x10,
                       mask=bytes(p[38:58]))


# --- test / calibration waveform ---------------------------------------------------

def test_waveform(amplitude: int = WAVEFORM_DEFAULT_AMPLITUDE, shape: int = 0) -> List[int]:
    """1024 12-bit samples. shape 0 = sine, 1 = triangle, 2 = square. With a non-zero
    *amplitude* (setup +0x20) samples are scaled by amplitude/4000*0.92 and offset by 0x800."""
    out = []
    scale = _f32(amplitude / 1000.0) / 4.0
    for i in range(WAVEFORM_POINTS):
        if shape == 0:
            s = int(math.sin(i * 3.1415926535 / 512.0) * WAVEFORM_FULL_SCALE)
        elif shape == 1:
            if i < 0x100:
                s = i << 3
            elif i < 0x200:
                s = 0x800 - (i * 8 - 0x800)
            elif i < 0x300:
                s = (i - 0x200) * -8
            else:
                s = i * 8 - 0x2000
        elif shape == 2:
            s = 0x7FF if i < 0x200 else -0x7FF
        else:
            raise ValueError("shape must be 0, 1 or 2")
        s = ((s + 0x8000) & 0xFFFF) - 0x8000
        if amplitude:
            s = int(scale * s * WAVEFORM_SCALE) + WAVEFORM_OFFSET
            s = ((s + 0x8000) & 0xFFFF) - 0x8000
        out.append(s)
    return out


def pack12(samples: Sequence[int]) -> bytes:
    """Two 12-bit samples per 3 bytes: lo(a), hi4(a) | hi4(b)<<4, lo(b)."""
    if len(samples) % 2:
        raise ValueError("need an even number of samples")
    b = bytearray()
    for k in range(0, len(samples), 2):
        a, c = samples[k] & 0xFFFF, samples[k + 1] & 0xFFFF
        b += bytes((a & 0xFF, ((a >> 8) & 0x0F) | ((c >> 4) & 0xF0), c & 0xFF))
    return bytes(b)


def unpack12(data: bytes) -> List[int]:
    """Unpack pairs of 12-bit numbers."""
    out = []
    for k in range(0, len(data) - 2, 3):
        a = data[k] | ((data[k + 1] & 0x0F) << 8)
        c = data[k + 2] | ((data[k + 1] & 0xF0) << 4)
        out += [a, c]
    return out


def waveform_packets(amplitude: int = WAVEFORM_DEFAULT_AMPLITUDE, shape: int = 0) -> List[bytes]:
    """The 14 upload packets: LOAD_WAVEFORM, 12 x 128-byte chunks, STOP.

    Chunk layout: ``81 40`` then for j = 1..128: byte 3j-1 = 0x0F, byte 3j = data."""
    data = pack12(test_waveform(amplitude, shape))
    pkts = [cmd_control(ControlOp.LOAD_WAVEFORM)]
    for k in range(WAVEFORM_PACKETS):
        p = bytearray(3 * 128 + 2)
        p[0], p[1] = 0x81, 0x40
        for j in range(1, 129):
            p[3 * j - 1] = 0x0F
            p[3 * j] = data[k * 128 + j - 1]
        pkts.append(bytes(p))
    pkts.append(cmd_control(ControlOp.STOP))
    return pkts


def is_waveform_chunk(packet: bytes) -> bool:
    """Tell whether a packet carries a part of the test waveform."""
    return len(packet) >= 386 and packet[0] == 0x81 and packet[1] == 0x40


def waveform_chunk_data(packet: bytes) -> bytes:
    """Return the data of a waveform packet."""
    return bytes(packet[3 * j] for j in range(1, 129))


# --- vendor request setup struct (Windows vendor-driver input) -----------------------------

VENDOR_SETUP = struct.Struct("<BBBBBxHH")   # VENDOR_OR_CLASS_REQUEST_CONTROL, 10 bytes


def pack_vendor_request(direction_in: bool, request: int, value: int = 0, index: int = VENDOR_INDEX) -> bytes:
    """direction(1=IN) type(2=vendor) recipient(0=device) reservedBits(1) request value index."""
    return VENDOR_SETUP.pack(1 if direction_in else 0, 2, 0, VENDOR_RESERVED_BITS, request, value, index)


def unpack_vendor_request(raw: bytes) -> Tuple[bool, int, int, int]:
    """Return direction, request, value, and index of a vendor request."""
    d, _t, _r, _res, req, value, index = VENDOR_SETUP.unpack(raw[:VENDOR_SETUP.size])
    return bool(d), req, value, index


# --- EEPROM ----------------------------------------------------------------------------

@dataclass
class Description:
    """128-byte ASCII block at EEPROM 0x0A."""
    fw_rev: str = ""
    analog_pn: str = ""
    analog_sn: str = ""
    analog_rev: str = ""
    digital_pn: str = ""
    digital_sn: str = ""
    digital_rev: str = ""
    led_pn: str = ""
    led_sn: str = ""
    led_rev: str = ""
    extra: bytes = bytes(DESCRIPTION_SIZE - 32)

    _FIELDS = (("fw_rev", 0, 2), ("analog_pn", 2, 4), ("analog_sn", 6, 4), ("analog_rev", 10, 2),
               ("digital_pn", 12, 4), ("digital_sn", 16, 4), ("digital_rev", 20, 2),
               ("led_pn", 22, 4), ("led_sn", 26, 4), ("led_rev", 30, 2))

    @classmethod
    def unpack(cls, raw: bytes) -> "Description":
        """Decode the description of a headbox."""
        if len(raw) < DESCRIPTION_SIZE:
            raise ProtocolError("description block is 128 bytes")
        kw = {name: raw[off:off + n].decode("latin-1") for name, off, n in cls._FIELDS}
        return cls(extra=bytes(raw[32:DESCRIPTION_SIZE]), **kw)

    def pack(self) -> bytes:
        """Return the description as bytes."""
        b = bytearray(DESCRIPTION_SIZE)
        for name, off, n in self._FIELDS:
            b[off:off + n] = getattr(self, name).encode("latin-1")[:n].ljust(n, b"\0")
        b[32:] = self.extra[:DESCRIPTION_SIZE - 32].ljust(DESCRIPTION_SIZE - 32, b"\0")
        return bytes(b)

    @property
    def serial_number(self) -> str:
        """Device serial number = digital board serial number (DBSN)."""
        return self.digital_sn.rstrip("\0")

    @property
    def is_rt_board(self) -> bool:
        """Whether the part number is that of the RT digital board."""
        return self.digital_pn.rstrip("\0") == "8548"

    def info_string(self, headbox: int) -> str:
        """One-line summary of the headbox boards and firmware."""
        c = lambda s: s.rstrip("\0")
        return (f"Headbox {headbox}: Digital(PN:{c(self.digital_pn)} SN:{c(self.digital_sn)}) "
                f"Analog(PN:{c(self.analog_pn)} SN:{c(self.analog_sn)}) Firm:{c(self.fw_rev)}")


@dataclass
class CalEntry:
    """Per-slot coefficients: raw counts -> calibrated counts = trunc((raw - offset) * gain)."""
    dc_offset: float = 0.0
    dc_gain: float = 1.0
    ac_offset: float = 0.0
    ac_gain: float = 1.0


_EE = struct.Struct("<8sBB128s1120s16s2f40sI")
assert _EE.size == EEPROM_IMAGE_SIZE


@dataclass
class EepromImage:
    """The 0x52E-byte image behind vendor request 0xA9."""
    header: bytes = EEPROM_HEADER                     # 0x000
    flag_008: int = 0                                  # 0x008
    valid: int = 1                                     # 0x009, forced to 1 on write
    description: Description = field(default_factory=Description)   # 0x00A
    calibration: List[CalEntry] = field(default_factory=lambda: [CalEntry() for _ in range(CALIBRATION_SLOTS)])  # 0x08A
    reserved_4ea: bytes = bytes(16)                    # 0x4EA
    ac_gain: float = 2010.0                            # 0x4FA  headbox gains
    dc_gain: float = 10.0                              # 0x4FE
    reserved_502: bytes = bytes(40)                    # 0x502
    option: int = OPTION_FULL_64                       # 0x52A

    @classmethod
    def unpack(cls, raw: bytes) -> "EepromImage":
        """Decode the EEPROM of a headbox."""
        if len(raw) < EEPROM_IMAGE_SIZE:
            raise ProtocolError(f"EEPROM image is {EEPROM_IMAGE_SIZE} bytes, got {len(raw)}")
        hdr, f8, valid, desc, cal, r1, acg, dcg, r2, opt = _EE.unpack(raw[:EEPROM_IMAGE_SIZE])
        vals = struct.unpack("<280f", cal)
        entries = [CalEntry(*vals[i * 4:i * 4 + 4]) for i in range(CALIBRATION_SLOTS)]
        return cls(hdr, f8, valid, Description.unpack(desc), entries, r1, acg, dcg, r2, opt)

    def pack(self) -> bytes:
        """Return the EEPROM as bytes."""
        if len(self.calibration) != CALIBRATION_SLOTS:
            raise ValueError("need 70 calibration entries")
        cal = struct.pack("<280f", *[v for e in self.calibration
                                     for v in (e.dc_offset, e.dc_gain, e.ac_offset, e.ac_gain)])
        return _EE.pack(self.header, self.flag_008, self.valid, self.description.pack(), cal,
                        self.reserved_4ea, self.ac_gain, self.dc_gain, self.reserved_502, self.option)

    def pack_for_write(self) -> bytes:
        """Image to write: fixed header and valid byte = 1."""
        raw = bytearray(self.pack())
        raw[0:8] = EEPROM_HEADER
        raw[9] = 1
        return bytes(raw)

    @property
    def full_64(self) -> bool:
        """Whether the headbox has all 64 unipolar inputs."""
        return self.option == OPTION_FULL_64

    def gains_plausible(self) -> bool:
        """False means the amplifier is probably not programmed correctly."""
        return 1500.0 <= self.ac_gain <= 4000.0 and 10.0 <= self.dc_gain <= 20.0


# --- scaling -------------------------------------------------------------------------

def headbox_resolution_uv(eeprom: EepromImage, ac: bool) -> float:
    """uV per calibrated count: 0.2980232 / headbox gain."""
    return ADC_UV_PER_LSB / (eeprom.ac_gain if ac else eeprom.dc_gain)


def slot_coefficients(eeprom: EepromImage, slot: int, ac: bool) -> Tuple[float, float]:
    """(offset, gain) applied to raw counts of *slot*. HL slots get headbox_gain / 0.286
    and no offset, so they read ~1.04 uV/count."""
    if slot in HIGH_LEVEL_SLOTS:
        return 0.0, _f32((eeprom.ac_gain if ac else eeprom.dc_gain) / HIGH_LEVEL_GAIN_DIVISOR)
    e = eeprom.calibration[slot]
    return (e.ac_offset, e.ac_gain) if ac else (e.dc_offset, e.dc_gain)


def calibrate(raw: int, offset: float, gain: float) -> int:
    """trunc((raw - offset) * gain), truncating toward zero."""
    return int((raw - offset) * gain)


# --- data stream ------------------------------------------------------------------------

@dataclass(frozen=True)
class StatusWord:
    """Status that comes with each sample."""
    raw: int

    @property
    def stimulus(self) -> int:
        """Stimulus trigger byte (positive logic, likely)."""
        return self.raw & 0xFF

    @property
    def response(self) -> int:
        """Response pad byte (likely); bit 7 is the deblocking line."""
        return (self.raw >> 8) & 0xFF

    @property
    def trigger(self) -> int:
        """Trigger code."""
        return self.raw & 0xFFFF

    @property
    def button(self) -> int:
        """Headbox key code (1 up, 2 down, 3 start/stop), bits 16..23."""
        return (self.raw >> 16) & 0xFF

    @property
    def deblock(self) -> bool:
        """Whether the inputs are being deblocked."""
        return bool(self.raw & STATUS_DEBLOCK_BIT)


@dataclass
class Point:
    """One sample of a headbox."""
    counter: int
    samples: Tuple[int, ...]
    status: Optional[int] = None


def words_from_bytes(data: bytes) -> array:
    """Unpack signed 32-bit words."""
    a = array("i")
    a.frombytes(bytes(data[:len(data) - len(data) % 4]))
    if sys.byteorder != "little":
        a.byteswap()
    return a


def words_to_bytes(words: Iterable[int]) -> bytes:
    """Pack signed 32-bit words."""
    a = array("i", [((w + 0x80000000) & 0xFFFFFFFF) - 0x80000000 for w in words])
    if sys.byteorder != "little":
        a.byteswap()
    return a.tobytes()


def encode_point(counter: int, samples: Sequence[int], status: Optional[int] = None) -> bytes:
    """Build the bytes of one sample, for the simulator."""
    return words_to_bytes([counter, *samples] + ([] if status is None else [status]))


def parse_points(data: bytes, nslots: int, status_word: bool) -> List[Point]:
    """Split whole points out of *data* (length must be a multiple of the point size)."""
    wpp = nslots + 1 + int(status_word)
    if len(data) % (wpp * 4):
        raise ProtocolError(f"{len(data)} bytes is not a whole number of {wpp * 4}-byte points")
    w = words_from_bytes(data)
    pts = []
    for i in range(0, len(w), wpp):
        pts.append(Point(w[i] & 0xFFFFFFFF, tuple(w[i + 1:i + 1 + nslots]),
                         (w[i + wpp - 1] & 0xFFFFFFFF) if status_word else None))
    return pts


class CounterCheck:
    """Expected-counter tracking per headbox (starts at 1 after every setup)."""

    def __init__(self, headbox: int = 0, first: int = 1):
        """Start at the first expected counter value."""
        self.headbox = headbox
        self.expected = first

    def check(self, points: Sequence[Point]) -> None:
        """Raise :class:`SequenceError` if a sample is missing."""
        for n, p in enumerate(points):
            if p.counter != (self.expected & 0xFFFFFFFF):
                raise SequenceError(self.headbox, self.expected, p.counter, n)
            self.expected += 1


# --- impedance ---------------------------------------------------------------------

def impedance_kohm(samples: Sequence[int], sample_rate: int, uv_per_count: float, rt_board: bool = False,
                   tone_hz: float = IMPEDANCE_TONE_HZ) -> float:
    """Single-bin DFT at the 30 Hz test tone -> peak-to-peak uV -> kOhm, clamped at 0.

    *uv_per_count* is the DC resolution (0.298/dc_gain)."""
    n = len(samples)
    if n == 0:
        return 0.0
    w = 2.0 * math.pi * tone_hz / sample_rate
    si = sum(x * math.sin(k * w) for k, x in enumerate(samples))
    co = sum(x * math.cos(k * w) for k, x in enumerate(samples))
    mag2 = si * si + co * co
    if mag2 <= 0.0:
        a_uv = (max(samples) - min(samples)) * uv_per_count
    else:
        a_uv = math.sqrt(mag2) * 4.0 / n * uv_per_count
    k, c = IMPEDANCE_RT if rt_board else IMPEDANCE_STD
    return max(0.0, a_uv * 10000.0 / k - c)


def global_channel(headbox: int, slot: int) -> int:
    """Return the channel number of an input of a headbox."""
    return headbox * SLOTS_PER_HEADBOX + slot


def split_channel(channel: int) -> Tuple[int, int]:
    """Return headbox and input of a channel number."""
    return divmod(channel, SLOTS_PER_HEADBOX)
