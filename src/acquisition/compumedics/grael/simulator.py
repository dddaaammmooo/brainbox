"""A software Grael for tests and demos.

It implements the device side of the protocol:
periodic beacons, replies on the control port, and a frame stream on TCP once
'Rate' has been received. Signals are synthetic (10 Hz alpha-like sine on EEG
channels, slow breathing on Thor/Abdo, SpO2 97 %, pulse 62 bpm).
"""

import logging
import math
import socket
import struct
import threading
import time
from typing import Optional, Tuple

from .constants import (BEACON_PORT, CONTROL_PORT, DATA_RATES, MAGIC, NUM_FLOAT_CHANNELS,
                        STREAM_PORT, DeviceModel, Opcode, Result, StatusFlags)
from . import packets as P
from .stream import encode_frame

log = logging.getLogger(__name__)


class GraelSimulator:
    """A device in software with beacons, the control protocol, and a sample stream."""

    def __init__(self, device_id: int = 0x00C0FFEE, name: str = "Sim Grael",
                 bind: str = "127.0.0.1", control_port: int = CONTROL_PORT,
                 stream_port: int = STREAM_PORT, beacon_target: Tuple[str, int] = ("127.0.0.1", BEACON_PORT),
                 beacon_interval: float = 1.0, model: int = DeviceModel.GRAEL_PSG):
        """Set up the state; :meth:`start` opens the sockets."""
        self.device_id = device_id
        self.name = name
        self.bind = bind
        self.control_port = control_port
        self.stream_port = stream_port
        self.beacon_target = beacon_target
        self.beacon_interval = beacon_interval
        self.model = int(model)
        self.ip = (bind, "255.255.255.0", "0.0.0.0")
        self.rate: Optional[int] = None
        self.waveform = (0, 0)
        self.ohms = {ch: 5e3 for ch in range(40)}  # contact of each electrode input
        self.leds = (0, 0)
        self.busy_replies = 0          # answer the next N commands with DEVICE_BUSY
        self.drop_replies = 0          # ignore the next N commands (tests retransmit)
        self.commands = []             # (opcode, payload) log for tests
        self._stop = threading.Event()
        self._threads = []
        self._streaming_to: Optional[str] = None

    # --- lifecycle --------------------------------------------------------
    def start(self) -> "GraelSimulator":
        """Open the sockets and start the background threads."""
        self._udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._udp.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._udp.bind((self.bind, self.control_port))
        self._udp.settimeout(0.2)
        self._tcp = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._tcp.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._tcp.bind((self.bind, self.stream_port))
        self._tcp.listen(1)
        self._tcp.settimeout(0.2)
        for fn in (self._control_loop, self._stream_loop, self._beacon_loop):
            t = threading.Thread(target=fn, daemon=True, name=f"grael-sim-{fn.__name__}")
            t.start()
            self._threads.append(t)
        return self

    def stop(self) -> None:
        """Stop the threads and close the sockets."""
        self._stop.set()
        for t in self._threads:
            t.join(timeout=2)
        self._udp.close()
        self._tcp.close()

    def __enter__(self):
        """Open on entering a ``with`` block."""
        return self.start()

    def __exit__(self, *exc):
        """Close on leaving the ``with`` block."""
        self.stop()

    # --- beacon -----------------------------------------------------------
    def _beacon_loop(self):
        """Send beacons at regular intervals."""
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        pkt = lambda: P.build_beacon(self.model, self.device_id, 0x0002_0001, self.ip[0], self.name)
        while not self._stop.is_set():
            try:
                s.sendto(pkt(), self.beacon_target)
            except OSError as exc:
                log.debug("beacon send failed: %s", exc)
            self._stop.wait(self.beacon_interval)
        s.close()

    # --- control ----------------------------------------------------------
    def _status(self) -> P.StatusInfo:
        """Return the current status."""
        flags = StatusFlags.OXIMETER_PRESENT | (StatusFlags.STREAMING if self._streaming_to else 0)
        return P.StatusInfo((2, 1), "00:11:22:AB:CD:EF", (3, 5), 42, self.ip[0], self.ip[1], self.ip[2],
                            self._streaming_to, StatusFlags(flags), self.name)

    def _control_loop(self):
        """Receive commands and answer them."""
        while not self._stop.is_set():
            try:
                data, src = self._udp.recvfrom(2048)
            except (socket.timeout, OSError):
                continue
            if len(data) < 12:
                continue
            magic, dev, op = struct.unpack_from("<III", data)
            if magic != MAGIC or dev != self.device_id:
                continue
            payload = data[12:]
            self.commands.append((op, payload))
            if self.drop_replies:
                self.drop_replies -= 1
                continue
            if self.busy_replies:
                self.busy_replies -= 1
                self._udp.sendto(P.build_reply(dev, op, Result.DEVICE_BUSY), src)
                continue
            self._udp.sendto(self._handle(op, payload), src)

    def _handle(self, op: int, payload: bytes) -> bytes:
        """Carry out one command and return the reply."""
        d = self.device_id
        if op == Opcode.GET_STATUS:
            return P.build_status_reply(d, self._status())
        if op == Opcode.IP_ADDRESS:
            if len(payload) >= 12:
                ip, mask, gw = struct.unpack_from("<III", payload)
                self.ip = (P.word_to_ip(ip), P.word_to_ip(mask), P.word_to_ip(gw))
            return P.build_reply(d, op, 0, struct.pack("<III", *(P.ip_to_word(x) for x in self.ip)))
        if op == Opcode.SET_NAME:
            self.name = payload.split(b"\0", 1)[0].decode("utf-8", "replace")
            return P.build_reply(d, op)
        if op == Opcode.SET_DATA_RATE:
            rate, _ = struct.unpack_from("<II", payload)
            if rate not in DATA_RATES:
                return P.build_reply(d, op, Result.BAD_PARAMETER)
            self.rate = rate
            return P.build_reply(d, op, 0, struct.pack("<I", rate))
        if op == Opcode.NONVOLATILE:
            page, = struct.unpack_from("<I", payload)
            if len(payload) > 4:
                return P.build_reply(d, op, 0, struct.pack("<I", page))
            if page == 3:
                return P.build_reply(d, op, 0, struct.pack("<IIBxxxI", page, 0xDEADBEEF, 0x01, 0))
            return P.build_reply(d, op, 0, struct.pack("<III", page, 0xDEADFACE, 0))
        if op == Opcode.SET_WAVEFORM:
            self.waveform = struct.unpack_from("<II", payload)
            return P.build_reply(d, op)
        if op == Opcode.SET_LEDS:
            self.leds = struct.unpack_from("<II", payload)
            return P.build_reply(d, op)
        if op == Opcode.LOAD_DAC:
            return P.build_reply(d, op, 0 if len(payload) == 256 else Result.BAD_PARAMETER)
        return P.build_reply(d, op, Result.BAD_COMMAND)

    # --- stream -----------------------------------------------------------
    def _stream_loop(self):
        """Accept one stream client at a time."""
        while not self._stop.is_set():
            try:
                conn, addr = self._tcp.accept()
            except (socket.timeout, OSError):
                continue
            self._streaming_to = addr[0]
            try:
                self._serve_stream(conn)
            except OSError:
                pass
            finally:
                self._streaming_to = None
                conn.close()

    def _serve_stream(self, conn: socket.socket):
        """Send frames in real time until the client leaves."""
        seq, t0 = 0, time.monotonic()
        while not self._stop.is_set():
            rate = self.rate or 256
            due = int((time.monotonic() - t0) * rate)
            if due <= seq:
                time.sleep(0.01)
                continue
            chunk = bytearray()
            for n in range(seq, due):
                t = n / rate
                floats = [0.0] * NUM_FLOAT_CHANNELS
                for ch in range(32):
                    floats[ch] = 50e-6 * math.sin(2 * math.pi * 10 * t + ch * 0.2)
                floats[32] = 1e-3 * math.exp(-((t % 1.0) - 0.2) ** 2 / 0.0005)   # ECG-ish spikes
                floats[49] = 0.5 * math.sin(2 * math.pi * 0.25 * t)               # Thor
                floats[50] = 0.4 * math.sin(2 * math.pi * 0.25 * t + 0.3)         # Abdo
                floats[54] = 1.0                                                  # Position: supine
                if self.waveform[0] == 0x10:  # impedance tone of 1 uA rms at 16 Hz; an open input saturates
                    for ch, ohm in self.ohms.items():
                        floats[ch] += min(ohm * 1e-6 * math.sqrt(2), 0.4457) * math.sin(2 * math.pi * 16 * t)
                elif self.waveform[0]:
                    for ch in range(32):
                        floats[ch] += 100e-6 * math.sin(2 * math.pi * 30 * t)
                ints = (97, 62, 0, int(1000 * math.sin(2 * math.pi * 1.03 * t)))
                chunk += encode_frame(n, floats, 1, ints)
            conn.sendall(chunk)
            seq = due
