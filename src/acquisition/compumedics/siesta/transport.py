"""UDP transport for the Siesta: registration, control requests, heartbeat.

The host owns four UDP sockets, all bound to ephemeral ports:

* register  - sends the 8-byte rego to device:5709 and receives its reply
* keepalive - receives device keepalive datagrams (only time-stamped)
* control   - sends commands to device:<control port from rego reply>, gets replies
* data      - receives the sample stream

The device learns the keepalive/control/data ports from the rego packet and
the host address (most likely) from its source address.
"""

import logging
import select
import socket
import threading
import time
from typing import Callable, List, Optional, Sequence, Tuple

from .constants import (COMMAND_TIMEOUT_S, CONTROL_PACKET_MAX, DATA_PACKET_SIZE, HEARTBEAT_INTERVAL_S,
                        REGISTER_PORT, Opcode)
from . import packets as P

log = logging.getLogger(__name__)


class SiestaTimeout(TimeoutError):
    """The device did not answer in time."""
    pass


def _udp(bind: str, port: int = 0) -> socket.socket:
    """Open a UDP socket."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind((bind, port))
    s.setblocking(False)
    return s


class SiestaLink:
    """The UDP connections to one device."""

    def __init__(self, host: str, serial: int, register_port: int = REGISTER_PORT,
                 bind: str = "", timeout: float = COMMAND_TIMEOUT_S, retries: int = 3,
                 heartbeat_interval: float = HEARTBEAT_INTERVAL_S):
        """Remember how to reach the device; :meth:`open` opens the sockets."""
        self.host = host
        self.serial = serial & 0xFFFF
        self.register_port = register_port
        self.bind = bind
        self.timeout = timeout
        self.retries = retries
        self.heartbeat_interval = heartbeat_interval
        self.control_port: Optional[int] = None
        self.last_keepalive: Optional[float] = None
        self.on_event: Optional[Callable[[P.DeviceEvent], None]] = None
        self.events: List[P.DeviceEvent] = []
        self.sock_register = self.sock_keepalive = self.sock_control = self.sock_data = None
        self._lock = threading.Lock()
        self._hb_stop = threading.Event()
        self._hb_thread: Optional[threading.Thread] = None

    # --- lifecycle --------------------------------------------------------
    def open(self) -> "SiestaLink":
        """Open the sockets."""
        self.sock_register = _udp(self.bind)
        self.sock_keepalive = _udp(self.bind)
        self.sock_control = _udp(self.bind)
        self.sock_data = _udp(self.bind)
        return self

    def close(self) -> None:
        """Stop the heartbeat and close the sockets."""
        self._hb_stop.set()
        if self._hb_thread:
            self._hb_thread.join(timeout=1.0)
            self._hb_thread = None
        for name in ("sock_register", "sock_keepalive", "sock_control", "sock_data"):
            s = getattr(self, name)
            if s is not None:
                s.close()
                setattr(self, name, None)

    def __enter__(self):
        """Open on entering a ``with`` block."""
        return self.open()

    def __exit__(self, *exc):
        """Close on leaving the ``with`` block."""
        self.close()

    @property
    def ports(self) -> Tuple[int, int, int]:
        """(keepalive, control, data) local ports announced in the rego."""
        return tuple(s.getsockname()[1] for s in (self.sock_keepalive, self.sock_control, self.sock_data))

    # --- registration -----------------------------------------------------
    def register(self, timeout: Optional[float] = None, attempts: int = 3) -> int:
        """Send the rego until the device answers; returns its control port.
        The host should re-send after 5 s of silence."""
        rego = P.build_rego(self.serial, *self.ports)
        wait = self.timeout if timeout is None else timeout
        for _ in range(attempts):
            self.sock_register.sendto(rego, (self.host, self.register_port))
            log.debug("rego -> %s:%d %s", self.host, self.register_port, rego.hex())
            r, _, _ = select.select([self.sock_register], [], [], wait)
            if r:
                data, src = self.sock_register.recvfrom(64)
                self.control_port = P.parse_rego_reply(data)
                log.debug("rego reply from %s: control port %d", src, self.control_port)
                self._start_heartbeat()
                return self.control_port
        raise SiestaTimeout(f"no rego reply from {self.host}:{self.register_port} (serial {self.serial})")

    def _start_heartbeat(self) -> None:
        """Start the thread that keeps the registration alive."""
        if self._hb_thread or self.heartbeat_interval <= 0:
            return
        self._hb_stop.clear()
        self._hb_thread = threading.Thread(target=self._heartbeat_loop, name="siesta-hb", daemon=True)
        self._hb_thread.start()

    def _heartbeat_loop(self) -> None:
        """Send heartbeats at regular intervals."""
        while not self._hb_stop.wait(self.heartbeat_interval):
            try:
                self.send(P.cmd_heartbeat(self.serial))
                self.drain_keepalive()
            except OSError:
                return

    def drain_keepalive(self) -> int:
        """Discard received keep-alive packets and return how many there were."""
        n = 0
        sock = self.sock_keepalive
        while sock is not None:
            try:
                sock.recv(512)
            except (BlockingIOError, OSError):
                break
            n += 1
            self.last_keepalive = time.monotonic()
        return n

    # --- control channel --------------------------------------------------
    def send(self, packet: bytes) -> None:
        """Send a control packet."""
        if self.control_port is None:
            raise RuntimeError("not registered")
        with self._lock:
            self.sock_control.sendto(packet, (self.host, self.control_port))
        log.debug("ctl -> %s", packet[:32].hex())

    def recv(self, timeout: float) -> Optional[P.ControlPacket]:
        """Next control packet; 'UE' events are recorded and returned too."""
        r, _, _ = select.select([self.sock_control], [], [], max(0.0, timeout))
        if not r:
            return None
        data = self.sock_control.recv(CONTROL_PACKET_MAX)
        try:
            pkt = P.parse_control(data)
        except P.ProtocolError as exc:
            log.debug("ignoring malformed control packet: %s", exc)
            return None
        log.debug("ctl <- %s %s", pkt.name, data[:32].hex())
        if pkt.opcode == Opcode.EVENT:
            ev = P.parse_event(pkt)
            self.events.append(ev)
            if self.on_event:
                self.on_event(ev)
        return pkt

    def request(self, packet: bytes, expect: int, timeout: Optional[float] = None,
                retries: Optional[int] = None) -> P.ControlPacket:
        """Send and wait for a reply carrying ``expect``. A reply with another opcode
        (other than 'UE') triggers an immediate re-send, and silence for the
        timeout re-sends too."""
        tmo = self.timeout if timeout is None else timeout
        tries = self.retries if retries is None else retries
        for attempt in range(tries + 1):
            self.send(packet)
            deadline = time.monotonic() + tmo
            while True:
                pkt = self.recv(deadline - time.monotonic())
                if pkt is None:
                    break
                if pkt.opcode == expect:
                    return pkt
                if pkt.opcode != Opcode.EVENT:
                    log.debug("unexpected %s while waiting for %s; re-sending", pkt.name, P.code2_str(expect))
                    break
            log.debug("retry %d for %s", attempt + 1, P.code2_str(expect))
        raise SiestaTimeout(f"no '{P.code2_str(expect)}' reply from {self.host}")

    def collect(self, packet: bytes, expect: int, done: Callable[[P.ControlPacket], bool],
                timeout: Optional[float] = None, retries: Optional[int] = None) -> List[P.ControlPacket]:
        """Send once and gather replies with ``expect`` until ``done(pkt)``;
        used for the multi-packet 'RM' montage read. Restarts on timeout."""
        tmo = self.timeout if timeout is None else timeout
        tries = self.retries if retries is None else retries
        for _ in range(tries + 1):
            got: List[P.ControlPacket] = []
            self.send(packet)
            deadline = time.monotonic() + tmo
            while True:
                pkt = self.recv(deadline - time.monotonic())
                if pkt is None:
                    break
                if pkt.opcode != expect:
                    continue
                got.append(pkt)
                deadline = time.monotonic() + tmo
                if done(pkt):
                    return got
        raise SiestaTimeout(f"incomplete '{P.code2_str(expect)}' transfer from {self.host}")

    # --- data channel -----------------------------------------------------
    def recv_data(self, timeout: float) -> Optional[bytes]:
        """Return the next data packet, or ``None`` after the timeout."""
        r, _, _ = select.select([self.sock_data, self.sock_control], [], [], max(0.0, timeout))
        if self.sock_control in r:
            self.recv(0)              # service events / stray replies while streaming
        if self.sock_data in r:
            return self.sock_data.recv(DATA_PACKET_SIZE + 64)
        return None
