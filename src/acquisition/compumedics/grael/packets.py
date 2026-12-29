"""Grael packet encoding/decoding (pure functions, no I/O).

Command:  <u32 0x12> <u32 device_id> <u32 opcode> [payload...]
Reply:    <u32 0x12> <u32 device_id> <u32 opcode> <u32 result> [payload...]
Beacon:   <u32 model> <u32 device_id> <u32 hw_version> ... <char name[] @0x1C>
All fields little-endian.
"""

import math
import socket
import struct
from dataclasses import dataclass, field
from typing import List, Optional, Sequence, Tuple

from .constants import MAGIC, DeviceModel, Opcode, Result, StatusFlags, Waveform

HEADER = struct.Struct("<III")
REPLY_HEADER = struct.Struct("<IIII")


def ip_to_word(ip: str) -> int:
    """IPv4 address as a number (10.0.0.1 = 0x0A000001). The Grael sends it
    little-endian like every other field, so the address bytes are reversed on
    the wire. The Neuvo differs: it keeps them in network order."""
    return struct.unpack("!I", socket.inet_aton(ip))[0]


def word_to_ip(value: int) -> str:
    """Inverse of :func:`ip_to_word`."""
    return socket.inet_ntoa(struct.pack("!I", value))


class ProtocolError(ValueError):
    """A datagram did not match the expected Grael layout."""


# --- commands ---------------------------------------------------------------

def build_command(device_id: int, opcode: int, payload: bytes = b"") -> bytes:
    """Build a command packet."""
    return HEADER.pack(MAGIC, device_id & 0xFFFFFFFF, opcode) + payload


def cmd_get_status(device_id: int) -> bytes:
    """Build the command that asks for the status."""
    return build_command(device_id, Opcode.GET_STATUS)


def cmd_read_prom(device_id: int, page: int) -> bytes:
    """Page 0 = calibration table, page 3 = option flags."""
    return build_command(device_id, Opcode.NONVOLATILE, struct.pack("<I", page))


def cmd_write_prom(device_id: int, page: int, block: bytes) -> bytes:
    """Build the command that writes one page of the non-volatile memory."""
    if len(block) > 512:
        raise ValueError("PROM block is at most 512 bytes")
    return build_command(device_id, Opcode.NONVOLATILE, struct.pack("<I", page) + block.ljust(512, b"\0"))


def cmd_set_data_rate(device_id: int, master_rate: int, resp_impedance: bool = False) -> bytes:
    """Build the command that sets the master rate in Hz."""
    return build_command(device_id, Opcode.SET_DATA_RATE, struct.pack("<II", master_rate, int(resp_impedance)))


def cmd_set_waveform(device_id: int, mode: int, param: int = 0) -> bytes:
    """Build the command that selects a test signal."""
    return build_command(device_id, Opcode.SET_WAVEFORM, struct.pack("<II", mode, param))


def cmd_load_dac(device_id: int, table: bytes) -> bytes:
    """Build the command that loads the waveform of the test signal."""
    if len(table) != 256:
        raise ValueError("DAC table must be exactly 256 bytes")
    return build_command(device_id, Opcode.LOAD_DAC, table)


def cmd_set_leds(device_id: int, mask_lo: int, mask_hi: int) -> bytes:
    """Build the command that lights the electrode LEDs."""
    return build_command(device_id, Opcode.SET_LEDS, struct.pack("<II", mask_lo, mask_hi))


def cmd_set_name(device_id: int, name: str) -> bytes:
    """UTF-8, NUL terminated, max 100 chars; the packet length is
    floor(len_with_nul / 4) * 4 + 20 bytes, zero padded."""
    raw = name[:100].encode("utf-8")[:219] + b"\0"
    payload_len = (len(raw) // 4) * 4 + 8
    return build_command(device_id, Opcode.SET_NAME, raw.ljust(payload_len, b"\0"))


def cmd_get_ip(device_id: int) -> bytes:
    """Header only: asks the device for its current IP settings. Send as broadcast."""
    return build_command(device_id, Opcode.IP_ADDRESS)


def cmd_set_ip(device_id: int, ip: str, netmask: str, gateway: str = "0.0.0.0") -> bytes:
    """Set static IP; ip='0.0.0.0' selects DHCP on v2 hardware. Send as broadcast."""
    return build_command(device_id, Opcode.IP_ADDRESS,
                         struct.pack("<III", ip_to_word(ip), ip_to_word(netmask), ip_to_word(gateway)))


# --- DAC test tables (regenerated, not copied) ------------------------------

def impedance_sine_table() -> bytes:
    """256-sample unsigned 8-bit sine centred on 128 (impedance test tone)."""
    return bytes(max(0, min(255, math.floor(128 + 128 * math.sin(2 * math.pi * k / 256)))) for k in range(256))


def calibration_square_table() -> bytes:
    """25% duty square wave (calibration signal)."""
    return bytes([0xCB] * 64 + [0x67] * 192)


# --- replies ----------------------------------------------------------------

@dataclass
class Reply:
    """Answer to a command."""
    device_id: int
    opcode: int
    result: int
    payload: bytes
    raw: bytes = field(repr=False, default=b"")

    @property
    def ok(self) -> bool:
        """Whether the command succeeded."""
        return self.result == Result.OK

    def words(self) -> Tuple[int, ...]:
        """Return the payload as 32-bit numbers."""
        n = len(self.payload) // 4
        return struct.unpack_from(f"<{n}I", self.payload)


def parse_reply(data: bytes) -> Reply:
    """A reply must be >= 16 bytes and start with the 0x12 magic."""
    if len(data) < REPLY_HEADER.size:
        raise ProtocolError(f"reply too short ({len(data)} bytes)")
    magic, dev, op, result = REPLY_HEADER.unpack_from(data)
    if magic != MAGIC:
        raise ProtocolError(f"bad magic 0x{magic:X}")
    return Reply(dev, op, result, data[REPLY_HEADER.size:], data)


@dataclass
class StatusInfo:
    """Decoded 'DSts' reply."""
    hardware_version: Tuple[int, int]
    mac: str
    firmware_version: Tuple[int, int]
    firmware_build: int
    ip: str
    netmask: str
    gateway: str
    stream_destination: Optional[str]
    flags: StatusFlags
    name: str

    @property
    def mode(self) -> str:
        """What the device is doing: idle, raw, cooked, or test."""
        f = int(self.flags)
        if not f & 3:
            return "idle"
        if f & 1:
            return "raw" if f & 4 else "cooked"
        return "test"

    @property
    def dhcp(self) -> bool:
        """Whether the address comes from a DHCP server."""
        return bool(self.flags & StatusFlags.DHCP)

    @property
    def oximeter_present(self) -> bool:
        """Whether an oximeter is connected."""
        return bool(self.flags & StatusFlags.OXIMETER_PRESENT)

    @property
    def calibration_bad(self) -> bool:
        """Whether the stored calibration is damaged."""
        return bool(self.flags & StatusFlags.CAL_DATA_BAD)


def parse_status(reply: Reply) -> StatusInfo:
    """Decode the answer to the status command."""
    d = reply.raw
    if len(d) < 0x38:
        raise ProtocolError(f"status reply too short ({len(d)} bytes)")
    hw, = struct.unpack_from("<I", d, 0x10)
    mac = d[0x14:0x1A]
    fw, build, ip, mask, gw, dest, flags = struct.unpack_from("<7I", d, 0x1C)
    name = d[0x38:0x38 + 65].split(b"\0", 1)[0].decode("utf-8", "replace") if len(d) > 0x38 else ""
    return StatusInfo(
        hardware_version=(hw >> 16, hw & 0xFFFF),
        mac=":".join(f"{b:02X}" for b in mac),
        firmware_version=(fw >> 16, fw & 0xFFFF),
        firmware_build=build,
        ip=word_to_ip(ip), netmask=word_to_ip(mask), gateway=word_to_ip(gw),
        stream_destination=word_to_ip(dest) if flags & 3 else None,
        flags=StatusFlags(flags & 0x3F),
        name=name,
    )


def parse_ip_reply(reply: Reply) -> Tuple[str, str, str]:
    """Return address, mask, and gateway."""
    w = reply.words()
    if len(w) < 3:
        raise ProtocolError("IpAd reply must carry 3 words")
    return word_to_ip(w[0]), word_to_ip(w[1]), word_to_ip(w[2])


@dataclass
class PromPage3:
    """Decoded content of memory page 3."""
    flags: int
    value: int


def parse_prom_reply(reply: Reply):
    """Page 0 -> list of raw calibration record bytes (layout not decoded yet);
    page 3 -> PromPage3. Returns None if the magic is missing."""
    d = reply.raw
    page, = struct.unpack_from("<I", d, 0x10)
    if len(d) < 0x1C:
        return None
    magic, = struct.unpack_from("<I", d, 0x14)
    if page == 3:
        if magic != 0xDEADBEEF:
            return None
        return PromPage3(d[0x18], struct.unpack_from("<I", d, 0x1C)[0] if len(d) >= 0x20 else 0)
    if magic != 0xDEADFACE:
        return None
    count, = struct.unpack_from("<I", d, 0x18)
    return {"count": min(count, 70), "records_blob": d[0x1C:]}


# --- discovery beacon -------------------------------------------------------

@dataclass
class Beacon:
    """What a device says about itself in its broadcasts."""
    model: int
    device_id: int
    hardware_version: int
    ip: str
    name: str
    source: Tuple[str, int]

    @property
    def model_name(self) -> str:
        """Name of the model, which also depends on the hardware version."""
        try:
            m = DeviceModel(self.model)
        except ValueError:
            return f"Unknown (0x{self.model:X})"
        if self.hardware_version >> 16 > 1:
            return m.label
        return {0x12: "Grael", 0x16: "Grael EEG"}.get(self.model, m.label)

    @property
    def address(self) -> str:
        """Best address to talk to: the advertised IP, else the packet source."""
        return self.ip if self.ip != "0.0.0.0" else self.source[0]


def parse_beacon(data: bytes, source: Tuple[str, int] = ("0.0.0.0", 0)) -> Beacon:
    """A beacon is valid if it is at least 32 bytes long and has a known model
    code."""
    if len(data) < 32:
        raise ProtocolError("beacon too short")
    model, dev, hw = struct.unpack_from("<III", data, 0)
    if model not in tuple(DeviceModel):
        raise ProtocolError(f"unknown model 0x{model:X}")
    ip, = struct.unpack_from("<I", data, 0x14)
    name = data[0x1C:0x1C + 100].split(b"\0", 1)[0].decode("utf-8", "replace")
    return Beacon(model, dev, hw, word_to_ip(ip), name, source)


def build_beacon(model: int, device_id: int, hw_version: int, ip: str, name: str) -> bytes:
    """Used by the simulator."""
    body = struct.pack("<IIIIII", model, device_id, hw_version, 0, 0, ip_to_word(ip)) + struct.pack("<I", 0)
    return body + name.encode("utf-8")[:99] + b"\0"


def build_status_reply(device_id: int, info: StatusInfo, result: int = 0) -> bytes:
    """Used by the simulator: inverse of parse_status."""
    mac = bytes(int(x, 16) for x in info.mac.split(":"))
    hw = (info.hardware_version[0] << 16) | info.hardware_version[1]
    fw = (info.firmware_version[0] << 16) | info.firmware_version[1]
    dest = ip_to_word(info.stream_destination or "0.0.0.0")
    body = REPLY_HEADER.pack(MAGIC, device_id, Opcode.GET_STATUS, result)
    body += struct.pack("<I", hw) + mac + b"\0\0" + struct.pack(
        "<7I", fw, info.firmware_build, ip_to_word(info.ip), ip_to_word(info.netmask),
        ip_to_word(info.gateway), dest, int(info.flags))
    name = info.name.encode("utf-8")[:64] + b"\0"
    body += name.ljust((len(name) + 3) // 4 * 4, b"\0")
    return body


def build_reply(device_id: int, opcode: int, result: int = 0, payload: bytes = b"") -> bytes:
    """Build the answer to a command, for the simulator."""
    return REPLY_HEADER.pack(MAGIC, device_id, opcode, result) + payload
