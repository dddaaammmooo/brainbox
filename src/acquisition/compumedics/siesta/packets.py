"""Siesta packet encoding/decoding (pure functions, no I/O).

Registration::

    <u16 serial LE> <u16 keepalive_port BE> <u16 control_port BE> <u16 data_port BE>

Registration reply::

    <u16 device_control_port BE> ...

Control packets (both directions, UDP)::

    <u16 serial> <u16 opcode> [payload...]      all little-endian

The serial number identifies the unit (it is also carried in the rego); the
opcode is a two-character constant such as ``'GS'`` (see :mod:`.constants`).
"""

import datetime as _dt
import struct
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Sequence, Tuple, Union

from .constants import (CONTROL_PACKET_MAX, DATA_PACKET_SIZE, DATA_SEQ_OFFSET, DATA_WORDS,
                        MONTAGE_CHUNK_WORDS, DataRecordFlags, MontageFunction, Opcode,
                        RecordType, StatusFlags, code2_str)

HEADER = struct.Struct("<HH")


class ProtocolError(ValueError):
    """A datagram did not match the expected Siesta layout."""


# --- registration -----------------------------------------------------------

def build_rego(serial: int, keepalive_port: int, control_port: int, data_port: int) -> bytes:
    """Ports are copied raw from ``getsockname()``, i.e. in
    network byte order, while the serial is a host-order u16."""
    return struct.pack("<H", serial & 0xFFFF) + struct.pack(">HHH", keepalive_port, control_port, data_port)


@dataclass(frozen=True)
class Rego:
    """Request to register a host."""
    serial: int
    keepalive_port: int
    control_port: int
    data_port: int


def parse_rego(data: bytes) -> Rego:
    """Decode a registration request."""
    if len(data) < 8:
        raise ProtocolError(f"rego packet too short ({len(data)} bytes)")
    serial, = struct.unpack_from("<H", data, 0)
    return Rego(serial, *struct.unpack_from(">HHH", data, 2))


def build_rego_reply(control_port: int, extra: bytes = b"") -> bytes:
    """Only the first u16 (big-endian control port) is meaningful to the host."""
    return struct.pack(">H", control_port) + extra[:6]


def parse_rego_reply(data: bytes) -> int:
    """Return the control port from the answer to a registration."""
    if len(data) < 2:
        raise ProtocolError("rego reply too short")
    return struct.unpack_from(">H", data, 0)[0]


# --- generic control packet -------------------------------------------------

@dataclass
class ControlPacket:
    """One command or answer."""
    serial: int
    opcode: int
    payload: bytes
    raw: bytes = field(repr=False, default=b"")

    @property
    def name(self) -> str:
        """Two-letter name of the command."""
        return code2_str(self.opcode)


def build(serial: int, opcode: int, payload: bytes = b"") -> bytes:
    """Build a control packet."""
    return HEADER.pack(serial & 0xFFFF, opcode & 0xFFFF) + payload


def parse_control(data: bytes) -> ControlPacket:
    """Decode a control packet."""
    if len(data) < HEADER.size:
        raise ProtocolError(f"control packet too short ({len(data)} bytes)")
    if len(data) > CONTROL_PACKET_MAX:
        raise ProtocolError(f"control packet too long ({len(data)} bytes)")
    serial, op = HEADER.unpack_from(data)
    return ControlPacket(serial, op, data[HEADER.size:], data)


# --- host -> device commands ------------------------------------------------

def cmd_global_status(serial: int) -> bytes:
    """'GS', 4 bytes."""
    return build(serial, Opcode.GLOBAL_STATUS)


def cmd_disk_info(serial: int) -> bytes:
    """'DI', 4 bytes."""
    return build(serial, Opcode.DISK_INFO)


def cmd_request_montage(serial: int) -> bytes:
    """'RM', 4 bytes. The device answers with a series of
    :class:`MontageChunk` packets ending in one with ``count == 0``."""
    return build(serial, Opcode.REQUEST_MONTAGE)


def cmd_heartbeat(serial: int) -> bytes:
    """'HB', 4 bytes, sent every 5 s to the device control port."""
    return build(serial, Opcode.HEARTBEAT)


def cmd_study_time(serial: int) -> bytes:
    """'ST', 4 bytes."""
    return build(serial, Opcode.STUDY_TIME)


def cmd_get_device_time(serial: int) -> bytes:
    """'TD', 4 bytes."""
    return build(serial, Opcode.DEVICE_TIME)


def cmd_set_device_time(serial: int, when: _dt.datetime) -> bytes:
    """'TD', 16 bytes: year, month, day, hour, minute, second as u16."""
    return build(serial, Opcode.DEVICE_TIME,
                 struct.pack("<6H", when.year, when.month, when.day, when.hour, when.minute, when.second))


def cmd_time_sync(serial: int, host_tick_ms: int) -> bytes:
    """'TI', 14 bytes: u32 0, u16 0, u32 host millisecond tick."""
    return build(serial, Opcode.TIME_SYNC, struct.pack("<IHI", 0, 0, host_tick_ms & 0xFFFFFFFF))


def cmd_data_record(serial: int, flags: int) -> bytes:
    """'SR', 6 bytes: u16 flags (:class:`DataRecordFlags`). The device answers
    with a 'GS' status reply."""
    return build(serial, Opcode.DATA_RECORD, struct.pack("<H", int(flags) & 0xFFFF))


def cmd_disable_radio(serial: int, value: int = 1) -> bytes:
    """'DR', 6 bytes."""
    return build(serial, Opcode.DISABLE_RADIO, struct.pack("<H", value))


def cmd_cal_voltage(serial: int, a: int, b: int) -> bytes:
    """'CV', 8 bytes. The host sends (0x14, 0x80) before impedance mode and
    (10, 0x400) before the calibration signal."""
    return build(serial, Opcode.CAL_VOLTAGE, struct.pack("<HH", a, b))


def cmd_impedance(serial: int, mask: int, param: int = 0x78) -> bytes:
    """'IO', 10 bytes: u32 electrode mask, u16 0x78."""
    return build(serial, Opcode.IMPEDANCE, struct.pack("<IH", mask & 0xFFFFFFFF, param))


def cmd_cal_signal(serial: int, on: bool) -> bytes:
    """'CO', 8 bytes: two u16, both 0xFFFF (on) or 0 (off)."""
    v = 0xFFFF if on else 0
    return build(serial, Opcode.CAL_SIGNAL, struct.pack("<HH", v, v))


def cmd_write_montage(serial: int, offset: int, words: Sequence[int]) -> bytes:
    """'WM', always 264 bytes: u16 offset, u16 count, 128 u16 data words."""
    if len(words) > MONTAGE_CHUNK_WORDS:
        raise ValueError("at most 128 words per WM chunk")
    body = struct.pack("<HH", offset, len(words)) + struct.pack(f"<{len(words)}H", *words)
    return build(serial, Opcode.WRITE_MONTAGE, body.ljust(0x104, b"\0"))


def cmd_montage_function(serial: int, items: Iterable[Tuple[int, bytes]]) -> bytes:
    """'MF': ``[u16 function, record bytes]...``.
    The whole packet is limited to 0x100 words."""
    body = b""
    for func, record in items:
        if len(record) % 2:
            raise ValueError("records are a whole number of u16 words")
        body += struct.pack("<H", func) + record
    if (len(body) + 4) // 2 > 0x100:
        raise ValueError("MF packet longer than 256 words")
    return build(serial, Opcode.MONTAGE_FUNCTION, body)


def cmd_set_global_status(serial: int, status: "GlobalStatus") -> bytes:
    """'GS' with the full 20-byte status block; used to change the
    CONFIGFLAGS word."""
    return build_global_status(serial, status)


# --- device -> host replies -------------------------------------------------

@dataclass
class GlobalStatus:
    """'GS' reply."""
    config_flags: int
    status_flags: int
    battery_raw: int
    battery_scale: float
    temperature_raw: int
    temperature_scale: float

    @property
    def flags(self) -> StatusFlags:
        """Status flags that are set."""
        return StatusFlags(self.status_flags)

    @property
    def streaming(self) -> bool:
        """Whether the device sends samples."""
        return bool(self.status_flags & StatusFlags.STREAMING)

    @property
    def ambulatory_recording(self) -> bool:
        """Whether the device records to its memory card."""
        return bool(self.status_flags & StatusFlags.AMBULATORY_RECORDING)

    @property
    def study_exists(self) -> bool:
        """Whether there is a study on the memory card."""
        return bool(self.status_flags & StatusFlags.STUDY_EXISTS)

    @property
    def battery_volts(self) -> float:
        """raw * scale, reported as 0 below 3.0 V."""
        v = self.battery_raw * self.battery_scale
        return v if v >= 3.0 else 0.0

    @property
    def temperature_c(self) -> float:
        """raw * scale; raw < 0x80 means "not available"."""
        return self.temperature_raw * self.temperature_scale if self.temperature_raw >= 0x80 else 0.0


_GS = struct.Struct("<HHHfHf")


def build_global_status(serial: int, st: GlobalStatus) -> bytes:
    """Build the status answer, for the simulator."""
    return build(serial, Opcode.GLOBAL_STATUS, _GS.pack(
        st.config_flags, st.status_flags, st.battery_raw, st.battery_scale,
        st.temperature_raw, st.temperature_scale))


def parse_global_status(pkt: ControlPacket) -> GlobalStatus:
    """Decode the status answer."""
    if len(pkt.payload) < _GS.size:
        raise ProtocolError(f"GS reply too short ({len(pkt.raw)} bytes)")
    return GlobalStatus(*_GS.unpack_from(pkt.payload))


@dataclass
class DiskInfo:
    """'DI' reply; only bit 0 of the first u32 is used ("FlashInserted")."""
    flags: int

    @property
    def flash_inserted(self) -> bool:
        """Whether a memory card is inserted."""
        return bool(self.flags & 1)


def build_disk_info(serial: int, flags: int) -> bytes:
    """Build the memory card answer, for the simulator."""
    return build(serial, Opcode.DISK_INFO, struct.pack("<I", flags))


def parse_disk_info(pkt: ControlPacket) -> DiskInfo:
    """Decode the memory card answer."""
    if len(pkt.payload) < 2:
        raise ProtocolError("DI reply too short")
    return DiskInfo(struct.unpack_from("<I", pkt.payload.ljust(4, b"\0"))[0])


@dataclass
class MontageChunk:
    """One 'RM' or 'WM' reply: u16 offset, u16 count, count u16 words.
    For RM, a chunk with ``count == 0`` ends the transfer and ``offset`` is
    then the total montage length in words.
    For WM, the device echoes offset/count of the chunk it stored."""
    opcode: int
    offset: int
    count: int
    words: Tuple[int, ...] = ()


def build_montage_chunk(serial: int, opcode: int, offset: int, words: Sequence[int] = (),
                        count: Optional[int] = None) -> bytes:
    """Build a packet with a part of the montage."""
    n = len(words) if count is None else count
    return build(serial, opcode, struct.pack("<HH", offset, n) + struct.pack(f"<{len(words)}H", *words))


def parse_montage_chunk(pkt: ControlPacket) -> MontageChunk:
    """Decode a packet with a part of the montage."""
    if len(pkt.payload) < 4:
        raise ProtocolError("montage chunk too short")
    offset, count = struct.unpack_from("<HH", pkt.payload)
    n = min(count, (len(pkt.payload) - 4) // 2)
    words = struct.unpack_from(f"<{n}H", pkt.payload, 4) if n else ()
    return MontageChunk(pkt.opcode, offset, count, tuple(words))


def parse_device_time(pkt: ControlPacket) -> Optional[_dt.datetime]:
    """'TD' reply: 6 x u16. Accept only year >= 1900, month 1..12,
    day 1..31, hour < 24, minute/second < 60; otherwise None."""
    if len(pkt.payload) < 12:
        raise ProtocolError("TD reply too short")
    y, mo, d, h, mi, s = struct.unpack_from("<6H", pkt.payload)
    if y < 1900 or not 1 <= mo <= 12 or not 1 <= d <= 31 or h > 23 or mi > 59 or s > 59:
        return None
    try:
        return _dt.datetime(y, mo, d, h, mi, s)
    except ValueError:
        return None


@dataclass
class TimeSyncReply:
    """'TI' reply payload (u32, u16, u32) Meaning of the fields is unknown."""
    a: int
    b: int
    c: int


def parse_time_sync(pkt: ControlPacket) -> TimeSyncReply:
    """Decode the answer to the time command."""
    if len(pkt.payload) < 10:
        raise ProtocolError("TI reply too short")
    return TimeSyncReply(*struct.unpack_from("<IHI", pkt.payload))


def parse_u32_reply(pkt: ControlPacket) -> int:
    """First payload u32: study time for 'ST', electrode mask for 'IO'."""
    return struct.unpack_from("<I", pkt.payload.ljust(4, b"\0"))[0]


def build_u32_reply(serial: int, opcode: int, value: int) -> bytes:
    """Build an answer that carries one number."""
    return build(serial, opcode, struct.pack("<I", value & 0xFFFFFFFF))


@dataclass
class DeviceEvent:
    """'UE' packet: 12-byte header (8 bytes after the opcode, meaning
    unknown) followed by NUL-terminated UTF-16 text."""
    header: bytes
    text: str

    @property
    def is_button(self) -> bool:
        """Whether the event button was pressed."""
        return self.text == "Button Event"


def build_event(serial: int, text: str, header: bytes = b"\0" * 8) -> bytes:
    """Build an event packet, for the simulator."""
    return build(serial, Opcode.EVENT, header[:8].ljust(8, b"\0") + text.encode("utf-16-le") + b"\0\0")


def parse_event(pkt: ControlPacket) -> DeviceEvent:
    """Decode an event packet."""
    hdr = pkt.payload[:8]
    text, _ = read_utf16z(pkt.payload, 8)
    return DeviceEvent(hdr, text)


def parse_montage_function_reply(pkt: ControlPacket) -> List[Tuple[int, "Record"]]:
    """Split an 'MF' reply into (function, record) pairs. A device-info reply
    is ``0x8003, <device-info record>``."""
    out = []
    p = pkt.payload
    pos = 0
    while pos + 6 <= len(p):
        func, = struct.unpack_from("<H", p, pos)
        rec, size = decode_record(p, pos + 2)
        out.append((func, rec))
        pos += 2 + size
    return out


# --- data socket ------------------------------------------------------------

def build_data_packet(words: Sequence[int], seq: int) -> bytes:
    """Build a packet of samples, for the simulator."""
    if len(words) != DATA_WORDS:
        raise ValueError("a data packet carries exactly 256 words")
    return struct.pack(f"<{DATA_WORDS}H", *[w & 0xFFFF for w in words]) + struct.pack("<H", seq & 0xFFFF)


def parse_data_packet(data: bytes) -> Tuple[Tuple[int, ...], int]:
    """Return (256 unsigned words, u16 sequence number)."""
    if len(data) < DATA_PACKET_SIZE:
        raise ProtocolError(f"data packet too short ({len(data)} bytes)")
    words = struct.unpack_from(f"<{DATA_WORDS}H", data)
    seq, = struct.unpack_from("<H", data, DATA_SEQ_OFFSET)
    return words, seq


# --- montage records --------------------------------------------------------

def read_utf16z(buf: bytes, pos: int) -> Tuple[str, int]:
    """Read a NUL-terminated UTF-16LE string; returns (text, new_pos)."""
    end = pos
    while end + 1 < len(buf) and buf[end:end + 2] != b"\0\0":
        end += 2
    text = buf[pos:end].decode("utf-16-le", "replace")
    return text, min(end + 2, len(buf))


def utf16z(text: str) -> bytes:
    """UTF-16LE plus a NUL word."""
    return text.encode("utf-16-le") + b"\0\0"


@dataclass
class Record:
    """Unknown/undecoded montage record kept verbatim for round-trips."""
    type: int
    body: bytes = b""

    def encode(self) -> bytes:
        """Return the record as bytes."""
        return struct.pack("<HH", self.type, 4 + len(self.body)) + self.body


@dataclass
class ChannelInfo:
    """Channel record 0x102."""
    input: int                 # +4  input number; < 35 is also the output slot
    kind: int = 0              # +6  4/5/6 select the auxiliary slot ranges
    gain_q15: int = 0x8000     # +8  calibration gain, value * 2**-15
    delay_ms: int = 0          # +10 acquisition delay in ms
    cal_id: int = 0xFFFF       # +12 id of the calibration record to use, 0xFFFF = none
    group_id: int = 0          # +14 id of the group record that gives the rate and range
    label: str = ""            # +16 UTF-16 NUL-terminated
    type: int = RecordType.CHANNEL

    @property
    def gain(self) -> float:
        """Gain as a factor."""
        return self.gain_q15 * 2.0 ** -15

    def encode(self) -> bytes:
        """Return the record as bytes."""
        tail = utf16z(self.label)
        return struct.pack("<8H", RecordType.CHANNEL, 0x10 + len(tail), self.input, self.kind,
                           self.gain_q15, self.delay_ms, self.cal_id, self.group_id) + tail


@dataclass
class GroupDef:
    """Group record 0x103. Shared by all
    channels with the same rate/range."""
    id: int                    # +4
    kind: int = 0              # +6  full scale: 3,4 -> 1.0; 5 -> 20.0; else 3.0
    divisor: int = 1           # +8  full scale is divided by this
    rate: int = 0              # +10 samples per frame (Hz)
    p12: int = 0               # +12 unknown (must not be 0xFFFF)
    p14: int = 0xFF00          # +14 unknown (0xFF00 = unset)
    p16: int = 0               # +16 unknown
    label: str = ""            # +18
    type: int = RecordType.GROUP

    @property
    def full_scale(self) -> float:
        """Full scale of the inputs in this group."""
        from .constants import GROUP_FULL_SCALE, GROUP_FULL_SCALE_DEFAULT
        return GROUP_FULL_SCALE.get(self.kind, GROUP_FULL_SCALE_DEFAULT)

    @property
    def units_per_count_range(self) -> float:
        """full_scale / divisor."""
        return self.full_scale / self.divisor if self.divisor else self.full_scale

    def encode(self) -> bytes:
        """Return the record as bytes."""
        tail = utf16z(self.label)
        return struct.pack("<9H", RecordType.GROUP, 0x12 + len(tail), self.id, self.kind, self.divisor,
                           self.rate, self.p12, self.p14, self.p16) + tail


@dataclass
class CalPoint:
    """One point of a calibration."""
    raw: int
    value: Optional[float] = None
    label: Optional[str] = None


@dataclass
class CalibrationRecord:
    """Calibration record 0x105.

    kind 0 or -2: points carry text labels (discrete steps);
    kind > 0: points carry float values and are fitted with a least-squares
    polynomial of order ``kind``."""
    id: int
    kind: int = 0
    lo: float = 0.0            # +8  unknown
    hi: float = 0.0            # +12 unknown
    label: str = ""
    points: List[CalPoint] = field(default_factory=list)
    type: int = RecordType.CALIBRATION

    @property
    def labelled(self) -> bool:
        """Whether the points carry texts instead of values."""
        return self.kind in (0, -2)

    def encode(self) -> bytes:
        """Return the record as bytes."""
        body = struct.pack("<hff", self.kind, self.lo, self.hi) + utf16z(self.label)
        for pt in self.points[:8]:
            body += struct.pack("<h", pt.raw)
            body += utf16z(pt.label or "") if self.labelled else struct.pack("<f", pt.value or 0.0)
        return struct.pack("<HHH", RecordType.CALIBRATION, 6 + len(body), self.id) + body


@dataclass
class DeviceInfo:
    """Device-info record 0x100: two u16 then the device name."""
    p4: int = 7
    p6: int = 0
    name: str = ""
    type: int = RecordType.DEVICE_INFO

    def encode(self) -> bytes:
        """Return the record as bytes."""
        tail = utf16z(self.name)
        return struct.pack("<4H", RecordType.DEVICE_INFO, 8 + len(tail), self.p4, self.p6) + tail


@dataclass
class MontageInfo:
    """Montage-info record 0x10B: u16 then two strings."""
    p4: int = 0
    name: str = ""
    description: str = ""
    type: int = RecordType.MONTAGE_INFO

    def encode(self) -> bytes:
        """Return the record as bytes."""
        tail = utf16z(self.name) + utf16z(self.description)
        return struct.pack("<3H", RecordType.MONTAGE_INFO, 6 + len(tail), self.p4) + tail


@dataclass
class EncodingFormat:
    """Encoding-format record 0x10E: three u16 (unknown, 0x10, 0). The
    0x10 is likely the sample width in bits."""
    p4: int = 0
    bits: int = 0x10
    p8: int = 0
    type: int = RecordType.ENCODING_FORMAT

    def encode(self) -> bytes:
        """Return the record as bytes."""
        return struct.pack("<5H", RecordType.ENCODING_FORMAT, 10, self.p4, self.bits, self.p8)


@dataclass
class EndRecord:
    """Marks the end of the montage."""
    type: int = RecordType.END

    def encode(self) -> bytes:
        """Return the record as bytes."""
        return struct.pack("<HH", RecordType.END, 4)


AnyRecord = Union[Record, ChannelInfo, GroupDef, CalibrationRecord, DeviceInfo, MontageInfo,
                  EncodingFormat, EndRecord]


def decode_record(buf: bytes, pos: int = 0) -> Tuple[AnyRecord, int]:
    """Decode one record at ``pos``; returns (record, size in bytes)."""
    if pos + 4 > len(buf):
        raise ProtocolError("truncated record header")
    rtype, size = struct.unpack_from("<HH", buf, pos)
    if rtype == RecordType.END:
        return EndRecord(), max(size, 4)
    if size < 4 or pos + size > len(buf):
        raise ProtocolError(f"record 0x{rtype:X} has bad length {size}")
    body = buf[pos:pos + size]
    try:
        if rtype == RecordType.CHANNEL:
            f = struct.unpack_from("<6H", body, 4)
            label, _ = read_utf16z(body, 0x10)
            return ChannelInfo(*f, label=label), size
        if rtype == RecordType.GROUP:
            f = struct.unpack_from("<7H", body, 4)
            label, _ = read_utf16z(body, 0x12)
            return GroupDef(*f, label=label), size
        if rtype == RecordType.CALIBRATION:
            cid, kind, lo, hi = struct.unpack_from("<Hhff", body, 4)
            label, p = read_utf16z(body, 0x10)
            rec = CalibrationRecord(cid, kind, lo, hi, label)
            while p + 2 <= size and len(rec.points) < 8:
                raw, = struct.unpack_from("<h", body, p)
                if rec.labelled:
                    text, p = read_utf16z(body, p + 2)
                    rec.points.append(CalPoint(raw, label=text))
                else:
                    if p + 6 > size:
                        break
                    rec.points.append(CalPoint(raw, value=struct.unpack_from("<f", body, p + 2)[0]))
                    p += 6
            return rec, size
        if rtype == RecordType.DEVICE_INFO:
            a, b = struct.unpack_from("<HH", body, 4)
            return DeviceInfo(a, b, read_utf16z(body, 8)[0]), size
        if rtype == RecordType.MONTAGE_INFO:
            a, = struct.unpack_from("<H", body, 4)
            name, p = read_utf16z(body, 6)
            desc, _ = read_utf16z(body, p)
            return MontageInfo(a, name, desc), size
        if rtype == RecordType.ENCODING_FORMAT and size >= 10:
            return EncodingFormat(*struct.unpack_from("<3H", body, 4)), size
    except struct.error as exc:
        raise ProtocolError(f"record 0x{rtype:X}: {exc}") from None
    return Record(rtype, body[4:]), size


def words_to_bytes(words: Sequence[int]) -> bytes:
    """Pack 16-bit words."""
    return struct.pack(f"<{len(words)}H", *words)


def bytes_to_words(data: bytes) -> Tuple[int, ...]:
    """Unpack 16-bit words."""
    if len(data) % 2:
        data += b"\0"
    return struct.unpack(f"<{len(data) // 2}H", data)


def decode_records(words: Sequence[int]) -> List[AnyRecord]:
    """Walk a montage image."""
    buf = words_to_bytes(words)
    out: List[AnyRecord] = []
    pos = 0
    while pos + 4 <= len(buf):
        rec, size = decode_record(buf, pos)
        out.append(rec)
        pos += size
        if isinstance(rec, EndRecord):
            break
    return out


def encode_records(records: Iterable[AnyRecord]) -> Tuple[int, ...]:
    """Serialise records into a montage image, appending the end record if missing."""
    data = b""
    last = None
    for rec in records:
        data += rec.encode()
        last = rec
    if not isinstance(last, EndRecord):
        data += EndRecord().encode()
    return bytes_to_words(data)
