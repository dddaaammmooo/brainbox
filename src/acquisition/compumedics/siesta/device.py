"""High-level Siesta API.

Typical use::

    from acquisition.compumedics.siesta import SiestaDevice
    with SiestaDevice("192.168.0.50", serial=1234) as dev:
        print(dev.status)
        for ch in dev.montage.channels:
            print(ch.input, ch.label, ch.rate)
        for frame in dev.stream(duration=10):
            print(frame.counter, frame.values(4)[:4])

Session order (host states in parentheses):

    rego (REGISTER) -> 'GS' (COMMAND) -> 'DI' -> 'RM' x N (MONTAGE_READ_WAIT)
    -> IDLE -> 'SR' 0x10 [| 0x08] (DATA_ON_WAIT, answered by 'GS') -> DATA
    -> 'SR' 0 (DATA_OFF_WAIT) -> IDLE
"""

import datetime as _dt
import logging
import time
from typing import Iterator, List, Optional, Sequence

from .constants import (CAL_VOLTAGE_IMPEDANCE, CAL_VOLTAGE_SIGNAL, IMPEDANCE_TEST_PARAM,
                        MONTAGE_CHUNK_WORDS, REGISTER_PORT, DataRecordFlags, MontageFunction, Opcode)
from .montage import Montage
from . import packets as P
from .stream import Frame, FrameDecoder
from .transport import SiestaLink, SiestaTimeout

log = logging.getLogger(__name__)


class SiestaDevice:
    """One Siesta: settings, montage, and samples."""

    def __init__(self, host: str, serial: int, register_port: int = REGISTER_PORT, bind: str = "",
                 timeout: float = 5.0, retries: int = 3, heartbeat_interval: float = 5.0):
        """Remember how to reach the device; :meth:`connect` opens the link."""
        self.link = SiestaLink(host, serial, register_port, bind, timeout, retries, heartbeat_interval)
        self.status: Optional[P.GlobalStatus] = None
        self.disk: Optional[P.DiskInfo] = None
        self.montage: Optional[Montage] = None
        self.streaming = False

    @property
    def serial(self) -> int:
        """Serial number of the device."""
        return self.link.serial

    # --- lifecycle --------------------------------------------------------
    def connect(self, read_montage: bool = True) -> "SiestaDevice":
        """Register with the device and read its status and montage."""
        self.link.open()
        self.link.register()
        self.status = self.global_status()
        self.disk = self.disk_info()
        if read_montage:
            self.montage = self.read_montage()
        return self

    def close(self, keep_ambulatory: bool = True) -> None:
        """On exit the host turns streaming off but leaves ambulatory
        recording running ('SR' 0x08) when it was on."""
        try:
            if self.streaming and self.link.control_port is not None:
                flags = DataRecordFlags.AMBULATORY if (keep_ambulatory and self.status
                                                       and self.status.ambulatory_recording) else 0
                self.set_data_record(flags)
        except (SiestaTimeout, OSError) as exc:
            log.debug("ignoring error while stopping: %s", exc)
        finally:
            self.streaming = False
            self.link.close()

    def __enter__(self):
        """Open on entering a ``with`` block."""
        return self.connect()

    def __exit__(self, *exc):
        """Close on leaving the ``with`` block."""
        self.close()

    # --- simple requests --------------------------------------------------
    def global_status(self) -> P.GlobalStatus:
        """Ask for the status."""
        st = P.parse_global_status(self.link.request(P.cmd_global_status(self.serial), Opcode.GLOBAL_STATUS))
        self.status = st
        return st

    def disk_info(self) -> P.DiskInfo:
        """Ask for the state of the memory card."""
        return P.parse_disk_info(self.link.request(P.cmd_disk_info(self.serial), Opcode.DISK_INFO))

    def device_time(self) -> Optional[_dt.datetime]:
        """Ask for the clock of the device."""
        return P.parse_device_time(self.link.request(P.cmd_get_device_time(self.serial), Opcode.DEVICE_TIME))

    def set_device_time(self, when: Optional[_dt.datetime] = None) -> None:
        """The device clock runs on local time."""
        when = when or _dt.datetime.now()
        self.link.request(P.cmd_set_device_time(self.serial, when), Opcode.DEVICE_TIME)

    def study_time(self) -> int:
        """Ask for the length of the study."""
        return P.parse_u32_reply(self.link.request(P.cmd_study_time(self.serial), Opcode.STUDY_TIME))

    def time_sync(self) -> P.TimeSyncReply:
        """Two-phase 'TI' exchange: the first
        reply triggers a second 'TI' with a fresh host tick."""
        tick = lambda: int(time.monotonic() * 1000) & 0xFFFFFFFF
        self.link.request(P.cmd_time_sync(self.serial, tick()), Opcode.TIME_SYNC)
        return P.parse_time_sync(self.link.request(P.cmd_time_sync(self.serial, tick()), Opcode.TIME_SYNC))

    def device_info(self) -> Optional[P.DeviceInfo]:
        """'MF' function 3 with an empty device-info record; reply 0x8003 + record."""
        pkt = self.link.request(P.cmd_montage_function(self.serial, [(MontageFunction.DEVICE_INFO,
                                                                       P.DeviceInfo().encode())]),
                                Opcode.MONTAGE_FUNCTION)
        for func, rec in P.parse_montage_function_reply(pkt):
            if func == MontageFunction.REPLY | MontageFunction.DEVICE_INFO and isinstance(rec, P.DeviceInfo):
                return rec
        return None

    def set_device_name(self, name: str) -> None:
        """'MF' function 1 carrying a device-info record."""
        rec = P.DeviceInfo(name=name).encode()
        self.link.request(P.cmd_montage_function(self.serial, [(MontageFunction.CONFIGURE, rec)]),
                          Opcode.MONTAGE_FUNCTION)

    def configure_channel(self, channel: P.ChannelInfo, cal: Optional[P.CalibrationRecord] = None) -> None:
        """'MF' function 1 with a channel record and optionally its calibration
        record."""
        items = [(MontageFunction.CONFIGURE, channel.encode())]
        if cal is not None:
            items.append((MontageFunction.CONFIGURE, cal.encode()))
        self.link.request(P.cmd_montage_function(self.serial, items), Opcode.MONTAGE_FUNCTION)

    # --- montage ----------------------------------------------------------
    def read_montage_words(self) -> List[int]:
        """Read the montage as it is stored."""
        pkts = self.link.collect(P.cmd_request_montage(self.serial), Opcode.REQUEST_MONTAGE,
                                 lambda p: P.parse_montage_chunk(p).count == 0)
        chunks = {}
        total = None
        for pkt in pkts:
            c = P.parse_montage_chunk(pkt)
            if c.count == 0:
                total = c.offset
            elif c.offset not in chunks:           # repeated offsets are ignored
                chunks[c.offset] = c.words
        words: List[int] = []
        while len(words) < (total or 0):           # chunks must tile 0..total
            part = chunks.get(len(words))
            if part is None:
                raise P.ProtocolError(f"montage chunk at word {len(words)} missing")
            words.extend(part)
        return words[:total]

    def read_montage(self) -> Montage:
        """Read and decode the montage."""
        self.montage = Montage.from_words(self.read_montage_words())
        return self.montage

    def write_montage(self, montage: Montage, verify: bool = True) -> Montage:
        """Chunked 'WM' upload: each 128-word chunk is echoed; a short echo is
        followed by an empty chunk, whose echo (count 0) ends the transfer. The
        montage is then read back."""
        words = list(montage.to_words())
        offset = 0
        chunk = words[:MONTAGE_CHUNK_WORDS]
        while True:
            reply = P.parse_montage_chunk(self.link.request(
                P.cmd_write_montage(self.serial, offset, chunk), Opcode.WRITE_MONTAGE))
            if reply.count == 0:
                break
            offset = reply.offset + reply.count
            chunk = words[offset:offset + MONTAGE_CHUNK_WORDS] if reply.count == MONTAGE_CHUNK_WORDS else []
        return self.read_montage() if verify else montage

    # --- acquisition control ---------------------------------------------
    def set_data_record(self, flags: int) -> P.GlobalStatus:
        """'SR' answered by a 'GS' status."""
        st = P.parse_global_status(self.link.request(P.cmd_data_record(self.serial, flags), Opcode.GLOBAL_STATUS))
        self.status = st
        self.streaming = bool(flags & DataRecordFlags.RADIO)
        return st

    def start(self, ambulatory: Optional[bool] = None) -> P.GlobalStatus:
        """Radio streaming on; ambulatory recording kept as is unless given
        (0x18 if already recording, else 0x10)."""
        if ambulatory is None:
            ambulatory = bool(self.status and self.status.ambulatory_recording)
        flags = DataRecordFlags.RADIO | (DataRecordFlags.AMBULATORY if ambulatory else 0)
        return self.set_data_record(flags)

    def stop(self) -> P.GlobalStatus:
        """Streaming off: 'SR' 0."""
        return self.set_data_record(DataRecordFlags.OFF)

    def disable_radio(self) -> None:
        """Stop the stream."""
        self.link.send(P.cmd_disable_radio(self.serial))

    def impedance_mode(self, mask: int) -> int:
        """'CV'(0x14,0x80) then 'IO'(mask, 0x78); returns the mask echoed in
        the 'IO' reply. Electrode impedance is measured from the data stream; walk the 32
        electrodes in four 8-bit groups."""
        self.link.request(P.cmd_cal_voltage(self.serial, *CAL_VOLTAGE_IMPEDANCE), Opcode.CAL_VOLTAGE)
        return P.parse_u32_reply(self.link.request(P.cmd_impedance(self.serial, mask, IMPEDANCE_TEST_PARAM),
                                                   Opcode.IMPEDANCE))

    def calibration_signal(self, on: bool = True) -> None:
        """'CV'(10,0x400) then 'CO'."""
        self.link.request(P.cmd_cal_voltage(self.serial, *CAL_VOLTAGE_SIGNAL), Opcode.CAL_VOLTAGE)
        self.link.request(P.cmd_cal_signal(self.serial, on), Opcode.CAL_SIGNAL)

    # --- streaming --------------------------------------------------------
    def frames(self, duration: Optional[float] = None, max_frames: Optional[int] = None,
               idle_timeout: float = 8.0) -> Iterator[Frame]:
        """Yield decoded frames (streaming must already be on)."""
        if self.montage is None:
            self.read_montage()
        dec = FrameDecoder(self.montage)
        self.decoder = dec
        end = time.monotonic() + duration if duration else None
        last_data = time.monotonic()
        count = 0
        while True:
            now = time.monotonic()
            if end is not None and now >= end:
                return
            pkt = self.link.recv_data(0.1 if end is None else min(0.1, end - now))
            if pkt is None:
                if time.monotonic() - last_data > idle_timeout:
                    raise SiestaTimeout("no sample data received")
                continue
            last_data = time.monotonic()
            try:
                frames = dec.feed(pkt)
            except P.ProtocolError as exc:
                log.debug("bad data packet: %s", exc)
                continue
            for fr in frames:
                yield fr
                count += 1
                if max_frames is not None and count >= max_frames:
                    return

    def stream(self, duration: Optional[float] = None, max_frames: Optional[int] = None,
               ambulatory: Optional[bool] = None) -> Iterator[Frame]:
        """start() + frames() + stop()."""
        self.start(ambulatory)
        try:
            yield from self.frames(duration, max_frames)
        finally:
            try:
                self.stop()
            except (SiestaTimeout, OSError) as exc:
                log.debug("stop failed: %s", exc)
