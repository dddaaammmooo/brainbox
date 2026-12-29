"""A software Siesta for tests and demos.

It implements the device side of the protocol as specified: rego on the
register port, replies on its own control port, keepalives
to the host keepalive port and the frame stream to the host data port once
'SR' enables the radio. Signals are synthetic (10 Hz sine on EEG inputs,
slow breathing on the effort belts, SpO2 97 %, pulse 62 bpm, supine).

The default montage uses the documented record types and layouts; its
numeric ranges are illustrative, not copied from a real unit.
"""

import datetime as _dt
import logging
import math
import socket
import struct
import threading
import time
from typing import Dict, List, Optional, Set, Tuple

from .constants import (DATA_WORDS, MONTAGE_CHUNK_WORDS, REGISTER_PORT, DataRecordFlags,
                        MontageFunction, Opcode, StatusFlags)
from .montage import Montage
from . import packets as P
from .stream import encode_frames

log = logging.getLogger(__name__)


def default_montage(rate: int = 256) -> Montage:
    """Eight EEG/EOG inputs, ECG, two effort belts, position, pulse, SpO2."""
    recs: List[P.AnyRecord] = [
        P.DeviceInfo(name="Sim Siesta"),
        P.EncodingFormat(),
        P.MontageInfo(name="Simulated PSG", description="pycompumedics"),
        P.GroupDef(1, kind=0, divisor=1000, rate=rate, label="EEG"),   # 3 mV p-p full scale
        P.GroupDef(2, kind=3, divisor=1, rate=rate // 4, label="DC"),
        P.GroupDef(3, kind=4, divisor=1, rate=16, label="Aux"),
        P.CalibrationRecord(7, kind=1, label="Thor", points=[P.CalPoint(-32768, -1.0), P.CalPoint(32767, 1.0)]),
    ]
    eeg = ["C3", "C4", "O1", "O2", "A1", "A2", "LOC", "ROC"]
    recs += [P.ChannelInfo(4 + i, group_id=1, label=n) for i, n in enumerate(eeg)]
    recs += [P.ChannelInfo(12, group_id=1, label="ECG1"),
             P.ChannelInfo(30, group_id=2, cal_id=7, label="Thor"),
             P.ChannelInfo(31, group_id=2, label="Abdo"),
             P.ChannelInfo(32, group_id=3, label="Pos"),
             P.ChannelInfo(33, group_id=3, label="Pulse"),
             P.ChannelInfo(34, group_id=3, label="SpO2")]
    return Montage(recs)


class SiestaSimulator:
    """A device in software that accepts a host, obeys commands, and sends samples."""

    def __init__(self, serial: int = 1234, bind: str = "127.0.0.1", register_port: int = REGISTER_PORT,
                 control_port: int = 0, montage: Optional[Montage] = None,
                 keepalive_interval: float = 1.0, realtime: bool = True):
        """Set up the state; :meth:`start` opens the sockets."""
        self.serial = serial & 0xFFFF
        self.bind = bind
        self.register_port = register_port
        self.control_port = control_port
        self.montage = montage or default_montage()
        self.montage_words = list(self.montage.to_words())
        self.keepalive_interval = keepalive_interval
        self.realtime = realtime
        self.flags = 0                     # SR flags
        self.study_exists = False
        self.flash_inserted = True
        self.battery = (2400, 0.0025)      # 6.0 V
        self.temperature = (0, 0.0)
        self.device_time = _dt.datetime(2024, 1, 1, 22, 0, 0)
        self.name = "Sim Siesta"
        self.impedance_mask = 0
        self.cal_signal = False
        self.commands: List[Tuple[int, bytes]] = []
        self.heartbeats = 0
        self.drop_replies = 0              # ignore the next N commands
        self.drop_data: Set[int] = set()   # data sequence numbers to skip
        self.duplicate_data: Set[int] = set()
        self.host: Optional[Tuple[str, P.Rego]] = None
        self._seq = 0
        self._counter = 0
        self._pending: List[int] = []
        self._t0 = 0.0
        self._sent_frames = 0
        self._stop = threading.Event()
        self._threads: List[threading.Thread] = []
        self._lock = threading.Lock()

    # --- lifecycle --------------------------------------------------------
    def start(self) -> "SiestaSimulator":
        """Open the sockets and start the background threads."""
        self._reg = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._reg.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._reg.bind((self.bind, self.register_port))
        self._reg.settimeout(0.1)
        self.register_port = self._reg.getsockname()[1]
        self._ctl = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._ctl.bind((self.bind, self.control_port))
        self._ctl.settimeout(0.1)
        self.control_port = self._ctl.getsockname()[1]
        self._out = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        for target in (self._register_loop, self._control_loop, self._data_loop):
            t = threading.Thread(target=target, daemon=True, name=f"siesta-sim-{target.__name__}")
            t.start()
            self._threads.append(t)
        return self

    def stop(self) -> None:
        """Stop the threads and close the sockets."""
        self._stop.set()
        for t in self._threads:
            t.join(timeout=2)
        for s in (self._reg, self._ctl, self._out):
            s.close()

    def __enter__(self):
        """Open on entering a ``with`` block."""
        return self.start()

    def __exit__(self, *exc):
        """Close on leaving the ``with`` block."""
        self.stop()

    # --- state ------------------------------------------------------------
    def status(self) -> P.GlobalStatus:
        """Return the current status."""
        sf = 0
        if self.flags & DataRecordFlags.RADIO:
            sf |= StatusFlags.STREAMING
        if self.flags & DataRecordFlags.AMBULATORY:
            sf |= StatusFlags.AMBULATORY_RECORDING
        if self.study_exists:
            sf |= StatusFlags.STUDY_EXISTS
        return P.GlobalStatus(0, int(sf), self.battery[0], self.battery[1], *self.temperature)

    # --- register ---------------------------------------------------------
    def _register_loop(self) -> None:
        """Answer hosts that want to register."""
        while not self._stop.is_set():
            try:
                data, src = self._reg.recvfrom(64)
            except (socket.timeout, OSError):
                continue
            try:
                rego = P.parse_rego(data)
            except P.ProtocolError:
                continue
            if rego.serial != self.serial:
                log.debug("rego for serial %d ignored (we are %d)", rego.serial, self.serial)
                continue
            with self._lock:
                self.host = (src[0], rego)
            self._reg.sendto(P.build_rego_reply(self.control_port), src)

    # --- control ----------------------------------------------------------
    def _reply(self, data: bytes) -> None:
        """Send a packet to the control port of the host."""
        if self.host:
            self._ctl.sendto(data, (self.host[0], self.host[1].control_port))

    def send_event(self, text: str = "Button Event") -> None:
        """Send an event, such as a press of the button."""
        self._reply(P.build_event(self.serial, text))

    def _control_loop(self) -> None:
        """Receive commands."""
        while not self._stop.is_set():
            try:
                data, src = self._ctl.recvfrom(2048)
            except (socket.timeout, OSError):
                continue
            try:
                pkt = P.parse_control(data)
            except P.ProtocolError:
                continue
            if pkt.serial != self.serial:
                continue
            if pkt.opcode == Opcode.HEARTBEAT:
                self.heartbeats += 1           # no reply: hosts treat an unexpected reply as a mismatch
                continue
            self.commands.append((pkt.opcode, pkt.payload))
            if self.drop_replies > 0:
                self.drop_replies -= 1
                continue
            self._handle(pkt)

    def _handle(self, pkt: P.ControlPacket) -> None:
        """Carry out one command and answer it."""
        s, op, pl = self.serial, pkt.opcode, pkt.payload
        if op == Opcode.GLOBAL_STATUS:
            self._reply(P.build_global_status(s, self.status()))
        elif op == Opcode.DISK_INFO:
            self._reply(P.build_disk_info(s, int(self.flash_inserted)))
        elif op == Opcode.REQUEST_MONTAGE:
            w = self.montage_words
            for off in range(0, len(w), MONTAGE_CHUNK_WORDS):
                self._reply(P.build_montage_chunk(s, op, off, w[off:off + MONTAGE_CHUNK_WORDS]))
            self._reply(P.build_montage_chunk(s, op, len(w), ()))
        elif op == Opcode.WRITE_MONTAGE:
            off, count = struct.unpack_from("<HH", pl)
            if count == 0:
                self.montage_words = self._wm_buf[:off] if hasattr(self, "_wm_buf") else self.montage_words
                self.montage = Montage.from_words(self.montage_words)
                self._reply(P.build_montage_chunk(s, op, off, (), count=0))
                return
            if off == 0:
                self._wm_buf = []
            words = list(struct.unpack_from(f"<{count}H", pl, 4))
            self._wm_buf[off:off + count] = words
            self._reply(P.build_montage_chunk(s, op, off, (), count=count))
        elif op == Opcode.DATA_RECORD:
            flags, = struct.unpack_from("<H", pl)
            with self._lock:
                if flags & DataRecordFlags.RADIO and not self.flags & DataRecordFlags.RADIO:
                    self._t0 = time.monotonic()
                    self._sent_frames = 0
                self.flags = flags
                if flags & DataRecordFlags.AMBULATORY:
                    self.study_exists = True
            self._reply(P.build_global_status(s, self.status()))
        elif op == Opcode.CAL_VOLTAGE:
            self._reply(P.build(s, op, pl[:4]))
        elif op == Opcode.IMPEDANCE:
            self.impedance_mask, = struct.unpack_from("<I", pl)
            self._reply(P.build_u32_reply(s, op, self.impedance_mask))
        elif op == Opcode.CAL_SIGNAL:
            self.cal_signal = struct.unpack_from("<H", pl)[0] != 0
            self._reply(P.build(s, op, pl[:4]))
        elif op == Opcode.DEVICE_TIME:
            if len(pl) >= 12:
                y, mo, d, h, mi, sec = struct.unpack_from("<6H", pl)
                self.device_time = _dt.datetime(y, mo, d, h, mi, sec)
            t = self.device_time
            self._reply(P.build(s, op, struct.pack("<6H", t.year, t.month, t.day, t.hour, t.minute, t.second)))
        elif op == Opcode.TIME_SYNC:
            _, _, host_tick = struct.unpack_from("<IHI", pl)
            dev_tick = int(time.monotonic() * 1000) & 0xFFFFFFFF
            self._reply(P.build(s, op, struct.pack("<IHI", dev_tick, 0, host_tick)))
        elif op == Opcode.STUDY_TIME:
            self._reply(P.build_u32_reply(s, op, 0))
        elif op == Opcode.MONTAGE_FUNCTION:
            items = P.parse_montage_function_reply(pkt)
            out = b""
            for func, rec in items:
                if func == MontageFunction.DEVICE_INFO:
                    out += struct.pack("<H", MontageFunction.REPLY | func) + P.DeviceInfo(name=self.name).encode()
                elif func == MontageFunction.CONFIGURE and isinstance(rec, P.DeviceInfo):
                    self.name = rec.name
            self._reply(P.build(s, op, out))
        elif op == Opcode.DISABLE_RADIO:
            with self._lock:
                self.flags &= ~DataRecordFlags.RADIO

    # --- data / keepalive -------------------------------------------------
    def _synth(self, counter: int) -> Dict[int, List[int]]:
        """Return the raw samples of one frame."""
        out: Dict[int, List[int]] = {}
        for ch in self.montage.channels:
            n = ch.rate
            if n <= 0:
                continue
            t0 = counter
            if ch.slot == 32:
                out[ch.input] = [0x84] * n
            elif ch.slot == 33:
                out[ch.input] = [62] * n
            elif ch.slot == 34:
                out[ch.input] = [97] * n
            elif ch.input in (30, 31):
                out[ch.input] = [int(16000 * math.sin(2 * math.pi * 0.25 * (t0 + k / n))) for k in range(n)]
            else:
                out[ch.input] = [int(8000 * math.sin(2 * math.pi * 10 * k / n + ch.input)) for k in range(n)]
        return out

    def _data_loop(self) -> None:
        """Send samples in real time and keep the registration alive."""
        next_ka = 0.0
        while not self._stop.is_set():
            with self._lock:
                host = self.host
                radio = bool(self.flags & DataRecordFlags.RADIO)
            now = time.monotonic()
            if host and now >= next_ka:
                next_ka = now + self.keepalive_interval
                try:
                    self._out.sendto(struct.pack("<HH", self.serial, 0), (host[0], host[1].keepalive_port))
                except OSError:
                    pass
            if not (host and radio):
                time.sleep(0.01)
                continue
            if self.realtime:
                due = int((now - self._t0) + 1) - self._sent_frames
                if due <= 0:
                    time.sleep(0.01)
                    continue
            self._pending += encode_frames(self.montage, [(self._counter, self._synth(self._counter))])
            self._counter += 1
            self._sent_frames += 1
            while len(self._pending) >= DATA_WORDS:
                words, self._pending = self._pending[:DATA_WORDS], self._pending[DATA_WORDS:]
                seq = self._seq
                self._seq = (self._seq + 1) & 0xFFFF
                if seq in self.drop_data:
                    continue
                pkt = P.build_data_packet(words, seq)
                try:
                    self._out.sendto(pkt, (host[0], host[1].data_port))
                    if seq in self.duplicate_data:
                        self._out.sendto(pkt, (host[0], host[1].data_port))
                except OSError:
                    pass
            if not self.realtime:
                time.sleep(0.002)
