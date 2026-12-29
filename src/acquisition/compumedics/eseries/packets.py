"""E-Series packet encoding/decoding (pure functions, no I/O).

Command (host -> 234.5.6.7:3456), 8 bytes:
    <u16 device_id> <u16 command> <u16 p1> <u16 p2>
Announcement (device -> 234.5.6.8:3456):
    <u16 device_id> [rest unknown; read at most 64 bytes]
Sample packet (device -> 234.6.<hi>.<lo>:3456):
    79 x int16: [0] device id (presumed) [1] u16 sequence [2..75] analog inputs
    [76] unknown [77] oximeter status + pulse [78] SpO2 + event flag
All fields little-endian.
"""

import struct
from dataclasses import dataclass, field
from typing import List, Optional, Sequence, Tuple

from .constants import (CAL_OFF, CAL_ON, EVENT_BIT, FIRST_ANALOG_WORD, LAST_ANALOG_WORD,
                        MASTER_RATE, PACKET_MIN_SIZE, PACKET_WORDS, PULSE_INVALID, SPO2_INVALID,
                        UNUSED, WORD_OXI_STATUS, WORD_SEQ, WORD_SPO2, Command)

COMMAND = struct.Struct("<HHHH")


class ProtocolError(ValueError):
    """A datagram did not match the expected E-Series layout."""


# --- commands ---------------------------------------------------------------

@dataclass(frozen=True)
class CommandPacket:
    """One command with its two parameters."""
    device_id: int
    command: int
    p1: int = UNUSED
    p2: int = UNUSED

    def encode(self) -> bytes:
        """Return the bytes to send."""
        return COMMAND.pack(self.device_id & 0xFFFF, self.command & 0xFFFF,
                            self.p1 & 0xFFFF, self.p2 & 0xFFFF)

    @property
    def name(self) -> str:
        """Name of the command, for logs."""
        try:
            return Command(self.command).name
        except ValueError:
            return f"CMD_{self.command}"


def parse_command(data: bytes) -> CommandPacket:
    """Decode a command packet."""
    if len(data) < COMMAND.size:
        raise ProtocolError(f"command too short ({len(data)} bytes)")
    return CommandPacket(*COMMAND.unpack_from(data))


def cmd_start(device_id: int, rate: int = MASTER_RATE) -> bytes:
    """Sent once after the announcement is seen and again by the stall
    watchdog: ``(3, 0x200, 0xFFFF)``."""
    return CommandPacket(device_id, Command.START, rate, UNUSED).encode()


def cmd_set_gain(device_id: int, hw_input: int, code: int) -> bytes:
    """``(4, word-2, (range_index % 5) << 8)``; see constants.gain_code."""
    return CommandPacket(device_id, Command.SET_GAIN, hw_input, code).encode()


def cmd_impedance_mode(device_id: int, on: bool) -> bytes:
    """Build the command that switches the impedance mode."""
    return CommandPacket(device_id, Command.IMPEDANCE_MODE, int(bool(on)), UNUSED).encode()


def cmd_electrode_leds(device_id: int, mask: int) -> List[bytes]:
    """Two packets: bank 0 carries bits 0-15, bank 1 bits 16-31. A set bit
    means "impedance above threshold" for that electrode."""
    return [CommandPacket(device_id, Command.ELECTRODE_LEDS, 0, mask & 0xFFFF).encode(),
            CommandPacket(device_id, Command.ELECTRODE_LEDS, 1, (mask >> 16) & 0xFFFF).encode()]


def photic_period(freq_hz: int) -> int:
    """``0x200 / (freq * 2)`` with integer division; 0 Hz -> 0 (off)."""
    return 0 if not freq_hz else int(MASTER_RATE / (freq_hz * 2))


def cmd_photic(device_id: int, freq_hz: int) -> bytes:
    """Build the command that sets the flash rate in Hz."""
    return CommandPacket(device_id, Command.PHOTIC, photic_period(freq_hz), UNUSED).encode()


def cmd_cal_signal(device_id: int, on: bool) -> bytes:
    """Build the command that switches the calibration signal."""
    return CommandPacket(device_id, Command.CAL_SIGNAL, CAL_ON if on else CAL_OFF, UNUSED).encode()


# --- announcement -----------------------------------------------------------

@dataclass(frozen=True)
class Announcement:
    """What a device says about itself in the announcement group."""
    device_id: int
    address: str
    payload: bytes = field(repr=False, default=b"")
    interface: str = "0.0.0.0"      # local address of the socket that heard it


def parse_announcement(data: bytes, src: Tuple[str, int] = ("", 0)) -> Announcement:
    """Only the first u16 (device id) has a known meaning; hosts match it
    against the configured device id."""
    if len(data) < 2:
        raise ProtocolError("announcement shorter than 2 bytes")
    return Announcement(struct.unpack_from("<H", data)[0], src[0], bytes(data[:64]))


def build_announcement(device_id: int, extra: bytes = b"") -> bytes:
    """Simulator helper. Only the first u16 is known to matter."""
    return struct.pack("<H", device_id & 0xFFFF) + extra


# --- sample packets ---------------------------------------------------------

def decode_ox_status(word77: int) -> int:
    """Oximeter status step from word 77 (channel 44):
    bit 13 -> 3 Off, bit 10 -> 1 Marginal, bits 9/11/12 -> 2 Poor, else 0 Good."""
    s = (word77 & 0xFFFF) >> 7
    if s & 0x40:
        return 3
    if s & 0x08:
        return 1
    if s & 0x34:
        return 2
    return 0


def decode_pulse(word77: int) -> int:
    """Bits 0-8 of word 77; 511 means invalid and is reported as 0."""
    v = word77 & 0x1FF
    return 0 if v == PULSE_INVALID else v


def decode_spo2(word78: int) -> int:
    """Bits 0-7 of word 78; 127 means invalid and is reported as 0."""
    v = word78 & 0xFF
    return 0 if v == SPO2_INVALID else v


def encode_oximeter(pulse: Optional[int], spo2: Optional[int], status: int = 0,
                    event: bool = False) -> Tuple[int, int]:
    """Inverse helper for the simulator: return (word77, word78)."""
    w77 = (PULSE_INVALID if pulse is None else pulse) & 0x1FF
    w77 |= {0: 0, 1: 1 << 10, 2: 1 << 9, 3: 1 << 13}[status]
    w78 = (SPO2_INVALID if spo2 is None else spo2) & 0xFF
    if event:
        w78 |= EVENT_BIT
    return w77, w78


@dataclass
class SamplePacket:
    """One 512 Hz sample of every input. ``words`` holds the 79 raw values
    as signed int16; words 1 and 76..78 are bit fields, use the properties."""
    words: Tuple[int, ...]
    interpolated: bool = False      # synthesised by the gap filler, not received
    raw: bytes = field(repr=False, default=b"")

    @property
    def device_id(self) -> int:
        """Number of the sending device."""
        return self.words[0] & 0xFFFF

    @property
    def seq(self) -> int:
        """Sequence number, 16 bits."""
        return self.words[WORD_SEQ] & 0xFFFF

    def u16(self, index: int) -> int:
        """Return a word as an unsigned number."""
        return self.words[index] & 0xFFFF

    @property
    def ox_status(self) -> int:
        """Status of the oximeter."""
        return decode_ox_status(self.u16(WORD_OXI_STATUS))

    @property
    def pulse(self) -> int:
        """Pulse rate in beats per minute."""
        return decode_pulse(self.u16(WORD_OXI_STATUS))

    @property
    def spo2(self) -> int:
        """Oxygen saturation in percent."""
        return decode_spo2(self.u16(WORD_SPO2))

    @property
    def event(self) -> bool:
        """Whether the event button is pressed."""
        return bool(self.u16(WORD_SPO2) & EVENT_BIT)

    def encode(self) -> bytes:
        """Return the packet as bytes."""
        return encode_sample_packet(self.words)


_PACKET = struct.Struct(f"<{PACKET_WORDS}h")


def _s16(v: int) -> int:
    """Convert the low 16 bits to a signed number."""
    v &= 0xFFFF
    return v - 0x10000 if v & 0x8000 else v


def encode_sample_packet(words: Sequence[int]) -> bytes:
    """Encode the words of a sample packet."""
    if len(words) != PACKET_WORDS:
        raise ValueError(f"need {PACKET_WORDS} words")
    return _PACKET.pack(*(_s16(w) for w in words))


def build_sample_packet(device_id: int, seq: int, analog: Sequence[int] = (),
                        status: Sequence[int] = (0, 0, 0)) -> bytes:
    """``analog`` fills words 2.. in order; ``status`` is words 76..78."""
    words = [0] * PACKET_WORDS
    words[0] = device_id
    words[1] = seq
    for i, v in enumerate(analog[:LAST_ANALOG_WORD - FIRST_ANALOG_WORD + 1]):
        words[FIRST_ANALOG_WORD + i] = v
    words[76:79] = list(status)
    return encode_sample_packet(words)


def parse_sample_packet(data: bytes) -> SamplePacket:
    """Accept anything >= 158 bytes; extra trailing bytes (use a
    512-byte receive buffer) are kept in ``raw`` but not interpreted."""
    if len(data) < PACKET_MIN_SIZE:
        raise ProtocolError(f"sample packet too short ({len(data)} < {PACKET_MIN_SIZE})")
    return SamplePacket(_PACKET.unpack_from(data), raw=bytes(data))


def interpolate(prev: SamplePacket, cur: SamplePacket, missing: int) -> List[SamplePacket]:
    """Recreate the ``missing - 1`` packets between ``prev`` and ``cur``: linear interpolation (truncating integer division) on words
    2..75, word 0 from ``prev``, sequence prev+1.., words 76..78 from ``cur``."""
    out = []
    for k in range(1, missing):
        w = list(prev.words)
        w[1] = _s16(prev.seq + k)
        for i in range(FIRST_ANALOG_WORD, LAST_ANALOG_WORD + 1):
            n = (cur.words[i] - prev.words[i]) * k
            q = abs(n) // missing                 # C division truncates toward 0
            w[i] = _s16(prev.words[i] + (q if n >= 0 else -q))
        w[76:79] = cur.words[76:79]
        out.append(SamplePacket(tuple(w), interpolated=True))
    return out
