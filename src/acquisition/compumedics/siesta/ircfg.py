"""Siesta infra-red configuration link.

Configuration (IP addresses, WLAN, option flags, clock) is not done over the
network but over IrDA SIR through a serial IR dongle (an Actisys
ACT-IR220L-compatible adapter).

Frame on the wire::

    C0  esc(u16 header LE, payload..., fcs_lo, fcs_hi)  C1

* bytes 0x7D, 0xC0, 0xC1 inside the frame are sent as 7D, b ^ 0x20;
* FCS = CRC-16/X.25 (reflected 0x8408, init 0xFFFF, complemented, low byte
  first) over the unescaped header and payload; a good frame leaves the
  residue 0xF0B8;
* header >> 13 is the frame type: 0 = device beacon, 1 (0x2000) = command or
  response; bit 0 of the header is a poll bit: the host may send one queued
  frame only after receiving a frame with this bit set.

Type-1 payloads have the same layout as the UDP control channel:
``u16 serial, u16 opcode (two-char constant, little-endian), payload``.

pyserial is only needed for :class:`SerialPort` and is imported lazily.
"""

import datetime as _dt
import ipaddress
import struct
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from enum import IntEnum, IntFlag
from typing import Callable, Deque, List, Optional, Tuple

from .constants import code2

BOF, EOF, ESC = 0xC0, 0xC1, 0x7D
CRC_INIT = 0xFFFF
CRC_GOOD_RESIDUE = 0xF0B8
MAX_FRAME = 600                    # receive buffer
HEADER_COMMAND = 0x2000            # host frames always use this header
POLL_BIT = 0x0001
RETRY_S = 4.0                      # timer 2 re-sends the outstanding frame
LINK_LOST_S = 4.0                  # timer 1: no beacon for 4 s -> device lost
BAUD_RATES = (9600, 19200, 38400, 115200)   # baud-rate index table
DONGLE_RTS_PULSES = {0: 0, 1: 1, 3: 3}      # RTS pulses per index (index 2 is not programmed)


class FrameType(IntEnum):
    """Kinds of infrared frames."""
    BEACON = 0
    COMMAND = 1
    UNUSED = 2


class IrOpcode(IntEnum):
    """Two-char literals; wire bytes are reversed (e.g. 'IP' 0x4950 -> 50 49)."""
    GLOBAL_STATUS = code2("GS")    # option flags
    IP_ADDRESS = code2("IP")       # IP addresses
    MAC_ADDRESS = code2("MA")      # MAC address
    TIME_DATE = code2("TD")        # clock
    VERSION = code2("VS")          # firmware version string
    WLAN_OPTIONS = code2("WO")     # 802.11 options


class Model(IntEnum):
    """Models that use the infrared link."""
    SIESTA = 7
    SAFIRO = 0x0B


class OptionFlags(IntFlag):
    """GS +4 option flags."""
    AUTO_START_FLASH_RECORDING = 0x1
    DISABLE_OFF_SWITCH = 0x2
    ENABLE_BATTERY_CHARGER = 0x4


class WlanFlags(IntFlag):
    """Options of the wireless network."""
    AD_HOC = 0x1
    WEP = 0x2
    KEY_128 = 0x4
    OPEN_AUTH = 0x8            # honoured from firmware 3.11


class IrError(Exception):
    """The infrared link failed or the device refused a setting."""
    pass


# --- CRC / framing ------------------------------------------------------------

def _make_table() -> Tuple[int, ...]:
    """Build the table for the checksum."""
    t = []
    for i in range(256):
        c = i
        for _ in range(8):
            c = (c >> 1) ^ 0x8408 if c & 1 else c >> 1
        t.append(c)
    return tuple(t)


CRC_TABLE = _make_table()       # 0x0000, 0x1189, ...


def crc_update(crc: int, data: bytes) -> int:
    """Continue a checksum over more data."""
    for b in data:
        crc = (crc >> 8) ^ CRC_TABLE[(crc ^ b) & 0xFF]
    return crc


def fcs16(data: bytes) -> int:
    """CRC-16/X.25 as appended to a frame (complemented)."""
    return crc_update(CRC_INIT, data) ^ 0xFFFF


def _escape(data: bytes) -> bytes:
    """Escape the bytes that have a special meaning."""
    out = bytearray()
    for b in data:
        if b in (BOF, EOF, ESC):
            out += bytes((ESC, b ^ 0x20))
        else:
            out.append(b)
    return bytes(out)


def encode_frame(header: int, payload: bytes) -> bytes:
    """Build a frame with its checksum."""
    body = struct.pack("<H", header & 0xFFFF) + payload
    return bytes((BOF,)) + _escape(body + struct.pack("<H", fcs16(body))) + bytes((EOF,))


@dataclass
class IrFrame:
    """One received frame."""
    header: int
    payload: bytes

    @property
    def type(self) -> int:
        """Kind of the frame, one of :class:`FrameType`."""
        return self.header >> 13

    @property
    def poll(self) -> bool:
        """Whether the sender expects an answer."""
        return bool(self.header & POLL_BIT)


class Deframer:
    """Byte-at-a-time receiver."""

    def __init__(self):
        """Start outside of a frame."""
        self.bad_frames = 0
        self._buf: Optional[bytearray] = None
        self._esc = False
        self._overflow = False

    def feed(self, data: bytes) -> List[IrFrame]:
        """Accept received bytes and return the complete frames."""
        out: List[IrFrame] = []
        for b in data:
            if b == BOF:
                self._buf, self._esc, self._overflow = bytearray(), False, False
            elif self._buf is None:
                continue
            elif b == EOF:
                frame = self._finish()
                if frame:
                    out.append(frame)
                self._buf = None
            elif b == ESC:
                self._esc = True
            else:
                if self._esc:
                    b ^= 0x20
                    self._esc = False
                if len(self._buf) >= MAX_FRAME:
                    self._overflow = True
                else:
                    self._buf.append(b)
        return out

    def _finish(self) -> Optional[IrFrame]:
        """Return the frame in the buffer, or ``None`` if it is damaged."""
        buf = bytes(self._buf)
        if self._esc or self._overflow or len(buf) < 4 or crc_update(CRC_INIT, buf) != CRC_GOOD_RESIDUE:
            self.bad_frames += 1
            return None
        return IrFrame(struct.unpack_from("<H", buf)[0], buf[2:-2])


# --- packets --------------------------------------------------------------------

def _hdr(serial: int, opcode: int) -> bytes:
    """Build the header of a command."""
    return struct.pack("<HH", serial & 0xFFFF, opcode & 0xFFFF)


def build_request(serial: int, opcode: int) -> bytes:
    """Read request: 4 bytes, reads the page ``opcode``."""
    return _hdr(serial, opcode)


def split(payload: bytes) -> Tuple[int, int, bytes]:
    """Return serial number, command, and data of a payload."""
    if len(payload) < 4:
        raise IrError("type-1 payload shorter than 4 bytes")
    serial, op = struct.unpack_from("<HH", payload)
    return serial, op, payload[4:]


def _bcd2(v: int) -> int:
    """Decode a two-digit BCD number."""
    return (v >> 4 & 0xF) * 10 + (v & 0xF)


@dataclass
class Beacon:
    """Frame type 0: device beacon."""
    model: int
    serial: int
    hardware: int
    firmware: int
    reserved: bytes = b"\0\0\0\0"
    name: str = ""

    @property
    def hardware_major(self) -> int:
        """Major hardware version."""
        return (self.hardware >> 12) * 10 + (self.hardware >> 8 & 0xF)

    @property
    def model_name(self) -> str:
        """Name of the model."""
        if self.model == Model.SAFIRO:
            return "Safiro"
        if self.model == Model.SIESTA:
            return "Siesta 802" if self.hardware_major == 2 else "Siesta"
        return "Unknown"

    @property
    def firmware_str(self) -> str:
        """Firmware version as text."""
        return f"{_bcd2(self.firmware >> 8)}.{_bcd2(self.firmware & 0xFF):02d}"

    @property
    def is_802(self) -> bool:
        """Whether this is the wireless hardware."""
        return self.hardware_major == 2

    def encode(self) -> bytes:
        """Return the beacon as bytes."""
        return (struct.pack("<4H", self.model, self.serial, self.hardware, self.firmware)
                + self.reserved[:4].ljust(4, b"\0") + self.name.encode("utf-16-le") + b"\0\0")


def parse_beacon(payload: bytes) -> Beacon:
    """Decode a beacon."""
    if len(payload) < 12:
        raise IrError("beacon too short")
    model, serial, hw, fw = struct.unpack_from("<4H", payload)
    raw = payload[12:]
    end = next((i for i in range(0, len(raw) - 1, 2) if raw[i:i + 2] == b"\0\0"), len(raw) & ~1)
    return Beacon(model, serial, hw, fw, payload[8:12], raw[:end].decode("utf-16-le", "replace"))


def build_options(serial: int, flags: int) -> bytes:
    """GS write: 6 bytes (send length this+0x18 = 6)."""
    return _hdr(serial, IrOpcode.GLOBAL_STATUS) + struct.pack("<H", int(flags))


def parse_options(payload: bytes) -> OptionFlags:
    """Decode the option flags."""
    _, _, body = split(payload)
    return OptionFlags(struct.unpack_from("<H", body.ljust(2, b"\0"))[0] & 0x7)


def _ip_u32(ip: str) -> int:
    """DDX_IPAddress DWORD: first octet in the most significant byte."""
    return int(ipaddress.IPv4Address(ip))


@dataclass
class IpConfig:
    """CIPAddressPkt: Siesta IP, destination (NetBeacon PC), gateway."""
    ip: str
    destination: str
    gateway: str = "0.0.0.0"

    def encode(self, serial: int) -> bytes:
        """Build the command that sets these addresses."""
        return _hdr(serial, IrOpcode.IP_ADDRESS) + struct.pack(
            "<III", _ip_u32(self.ip), _ip_u32(self.destination), _ip_u32(self.gateway))


def parse_ip(payload: bytes) -> IpConfig:
    """Decode the network addresses."""
    _, _, body = split(payload)
    if len(body) < 12:
        raise IrError("IP packet too short")
    return IpConfig(*(str(ipaddress.IPv4Address(v)) for v in struct.unpack_from("<III", body)))


def parse_mac(payload: bytes) -> str:
    """Decode the hardware address."""
    _, _, body = split(payload)
    if len(body) < 6:
        raise IrError("MAC packet too short")
    return "-".join(f"{b:02X}" for b in body[:6])


def build_mac(serial: int, mac: str) -> bytes:
    """Build a packet with the hardware address."""
    return _hdr(serial, IrOpcode.MAC_ADDRESS) + bytes(int(x, 16) for x in mac.replace(":", "-").split("-"))


def build_time(serial: int, when: _dt.datetime, zero_seconds: bool = True) -> bytes:
    """Clock write; seconds are sent as 0 by default."""
    s = 0 if zero_seconds else when.second
    return _hdr(serial, IrOpcode.TIME_DATE) + struct.pack("<6H", when.year, when.month, when.day,
                                                          when.hour, when.minute, s)


def parse_time(payload: bytes) -> Optional[_dt.datetime]:
    """Valid only for year 2000..2099 etc.; else None."""
    _, _, body = split(payload)
    if len(body) < 12:
        raise IrError("TD packet too short")
    y, mo, d, h, mi, s = struct.unpack_from("<6H", body)
    if not (2000 <= y <= 2099 and 1 <= mo <= 12 and 1 <= d <= 31 and h < 24 and mi < 60 and s < 60):
        return None
    try:
        return _dt.datetime(y, mo, d, h, mi, s)
    except ValueError:
        return None


def build_version(serial: int, text: str) -> bytes:
    """Build a packet with the version text."""
    return _hdr(serial, IrOpcode.VERSION) + text[:100].encode("utf-16-le") + b"\0\0"


def parse_version(payload: bytes) -> str:
    """Decode the version text."""
    _, _, body = split(payload)
    raw = body[:200]
    end = next((i for i in range(0, len(raw) - 1, 2) if raw[i:i + 2] == b"\0\0"), len(raw) & ~1)
    return raw[:end].decode("utf-16-le", "replace")


def pack_wep_key(key_hex: str) -> Tuple[int, ...]:
    """Hex digit i -> word i//4, nibble shift 12,8,4,0; 7 words."""
    key_hex = key_hex.strip()
    if any(c not in "0123456789abcdefABCDEF" for c in key_hex) or len(key_hex) > 28:
        raise ValueError("WEP key must be hex (10 digits for 40-bit, 26 for 128-bit)")
    words = [0] * 7
    for i, c in enumerate(key_hex):
        words[i // 4] |= int(c, 16) << (12 - 4 * (i % 4))
    return tuple(words)


def unpack_wep_key(words, digits: int) -> str:
    """Return the network key as hexadecimal digits."""
    return "".join(f"{(words[i // 4] >> (12 - 4 * (i % 4))) & 0xF:X}" for i in range(digits))


@dataclass
class WlanOptions:
    """CWLanOptionsPkt."""
    flags: int = 0
    power_save: int = 5                     # 0..5
    channel: int = 11                       # 1..14
    tx_power: int = 4                       # UI level; stored as 4 - level (0 = max)
    key_words: Tuple[int, ...] = (0,) * 7
    ssid: str = "Siesta"

    @property
    def key_hex(self) -> str:
        """Network key as hexadecimal digits, empty without encryption."""
        if not self.flags & WlanFlags.WEP:
            return ""
        return unpack_wep_key(self.key_words, 26 if self.flags & WlanFlags.KEY_128 else 10)

    def encode(self, serial: int) -> bytes:
        """Build the command that sets these options."""
        ssid = self.ssid[:32]
        return (_hdr(serial, IrOpcode.WLAN_OPTIONS)
                + struct.pack("<4H", self.flags, self.power_save, self.channel, (4 - self.tx_power) & 0xFFFF)
                + struct.pack("<7H", *self.key_words) + ssid.encode("utf-16-le") + b"\0\0")


def parse_wlan(payload: bytes) -> WlanOptions:
    """Decode the options of the wireless network."""
    _, _, body = split(payload)
    if len(body) < 0x16:
        raise IrError("WLAN options packet too short")
    flags, ps, ch, txp = struct.unpack_from("<4H", body)
    key = struct.unpack_from("<7H", body, 8)
    raw = body[0x16:0x16 + 64]
    end = next((i for i in range(0, len(raw) - 1, 2) if raw[i:i + 2] == b"\0\0"), len(raw) & ~1)
    return WlanOptions(flags, ps, ch, 4 - txp, key, raw[:end].decode("utf-16-le", "replace"))


# --- serial transport -----------------------------------------------------------

class SerialPort:
    """pyserial wrapper that also programs the IR dongle's baud rate."""

    def __init__(self, port: str, baud_index: int = 3):
        """Open the port at one of the supported speeds."""
        try:
            import serial  # noqa: F401  (optional dependency)
        except ImportError as exc:
            raise IrError("the IR link needs pyserial: pip install pyserial") from exc
        import serial
        self._s = serial.Serial(port, BAUD_RATES[baud_index], bytesize=8, parity="N", stopbits=1,
                                timeout=0.005, rtscts=False, dsrdtr=False, xonxoff=False)
        self.program_dongle(baud_index)

    def program_dongle(self, baud_index: int) -> None:
        """DTR pulse resets the dongle, each RTS pulse steps its baud rate."""
        s = self._s
        s.rts, s.dtr = True, True
        time.sleep(0.02)
        s.dtr = False
        time.sleep(0.02)
        s.dtr = True
        time.sleep(0.06)
        for _ in range(DONGLE_RTS_PULSES.get(baud_index, 0)):
            s.rts = False
            time.sleep(0.02)
            s.rts = True
            time.sleep(0.02)

    def read(self, n: int = 256) -> bytes:
        """Return received bytes."""
        return self._s.read(n)

    def write(self, data: bytes) -> None:
        """Send bytes."""
        self._s.write(data)

    def close(self) -> None:
        """Close the port."""
        self._s.close()


class IrLink:
    """Half-duplex, device-paced link: queued frames go out only after a
    received frame carries the poll bit; the outstanding request is re-sent
    every 4 s until ``timeout``."""

    def __init__(self, port, retry_s: float = RETRY_S):
        """Use an open port; ``retry_s`` is the time before a command is sent again."""
        self.port = port                 # needs read(n) -> bytes and write(bytes)
        self.retry_s = retry_s
        self.deframer = Deframer()
        self.beacon: Optional[Beacon] = None
        self.last_beacon = 0.0
        self._queue: Deque[bytes] = deque()
        self._replies: Deque[bytes] = deque()

    def close(self) -> None:
        """Close the port."""
        self.port.close()

    def pump(self, wait: float = 0.0) -> None:
        """Handle received frames for some time."""
        end = time.monotonic() + wait
        while True:
            data = self.port.read(256)
            for fr in self.deframer.feed(data or b""):
                if fr.type == FrameType.BEACON:
                    try:
                        self.beacon = parse_beacon(fr.payload)
                        self.last_beacon = time.monotonic()
                    except IrError:
                        pass
                elif fr.type == FrameType.COMMAND:
                    self._replies.append(fr.payload)
                if fr.poll and self._queue:
                    self.port.write(self._queue.popleft())
            if time.monotonic() >= end:
                return
            if not data:
                time.sleep(0.005)

    def wait_beacon(self, timeout: float = 10.0) -> Beacon:
        """Wait until a device is in front of the port."""
        end = time.monotonic() + timeout
        while self.beacon is None:
            if time.monotonic() > end:
                raise IrError("no Siesta beacon received over IR")
            self.pump(0.05)
        return self.beacon

    def request(self, payload: bytes, timeout: float = 20.0) -> bytes:
        """Queue a type-1 frame and return the first reply with the same opcode."""
        _, op, _ = split(payload)
        frame = encode_frame(HEADER_COMMAND, payload)
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            self._queue.clear()
            self._queue.append(frame)
            resend = time.monotonic() + self.retry_s
            while time.monotonic() < min(resend, end):
                self.pump(0.02)
                while self._replies:
                    rep = self._replies.popleft()
                    if len(rep) >= 4 and split(rep)[1] == op:
                        return rep
        raise IrError(f"no reply to IR request 0x{op:04X}")

    # --- convenience --------------------------------------------------------
    def _serial(self) -> int:
        """Return the serial number of the device."""
        return self.wait_beacon().serial

    def read_page(self, opcode: int) -> bytes:
        """Ask for one group of settings."""
        return self.request(build_request(self._serial(), opcode))

    def options(self) -> OptionFlags:
        """Read the option flags."""
        return parse_options(self.read_page(IrOpcode.GLOBAL_STATUS))

    def set_options(self, flags: int) -> OptionFlags:
        """Set the option flags and check the answer."""
        got = parse_options(self.request(build_options(self._serial(), flags)))
        if int(got) != int(flags) & 7:
            raise IrError("Siesta option flags update failed")
        return got

    def ip_config(self) -> IpConfig:
        """Read the network addresses."""
        return parse_ip(self.read_page(IrOpcode.IP_ADDRESS))

    def set_ip_config(self, cfg: IpConfig) -> IpConfig:
        """Set the network addresses and check the answer."""
        got = parse_ip(self.request(cfg.encode(self._serial())))
        if got != cfg:
            raise IrError("IP address update failed")
        return got

    def mac(self) -> str:
        """Read the hardware address."""
        return parse_mac(self.read_page(IrOpcode.MAC_ADDRESS))

    def version(self) -> str:
        """Read the version text."""
        return parse_version(self.read_page(IrOpcode.VERSION))

    def device_time(self) -> Optional[_dt.datetime]:
        """Read the clock."""
        return parse_time(self.read_page(IrOpcode.TIME_DATE))

    def set_device_time(self, when: Optional[_dt.datetime] = None) -> Optional[_dt.datetime]:
        """Set the clock, to the time of the host by default."""
        when = when or _dt.datetime.now()
        for _ in range(3):              # echo year..minute must match, else retry
            got = parse_time(self.request(build_time(self._serial(), when)))
            if got and got.replace(second=0) == when.replace(second=0, microsecond=0):
                return got
        raise IrError("device clock update failed")

    def wlan(self) -> WlanOptions:
        """Read the options of the wireless network."""
        return parse_wlan(self.read_page(IrOpcode.WLAN_OPTIONS))

    def set_wlan(self, opts: WlanOptions) -> WlanOptions:
        """Set the options of the wireless network and check the answer."""
        got = parse_wlan(self.request(opts.encode(self._serial())))
        if got != opts:
            raise IrError("WLAN options update failed")
        return got
