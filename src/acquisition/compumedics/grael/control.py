"""UDP command/response channel (port 5705).

One command in flight at a time, re-sent every 1.5 s until a reply with the
same opcode arrives; give up after about 6 s.
"""

import logging
import socket
import threading
import time
from typing import Optional, Tuple

from .constants import CONTROL_PORT, RETRANSMIT_S, Result
from .packets import ProtocolError, Reply, parse_reply

log = logging.getLogger(__name__)


class CommandError(RuntimeError):
    """The device refused a command."""

    def __init__(self, reply: Reply):
        """Keep the reply for the caller."""
        super().__init__(f"device returned {Result.describe(reply.result)} ({reply.result})")
        self.reply = reply


class CommandTimeout(TimeoutError):
    """The device did not answer in time."""
    pass


def should_retry(result: int, attempt: int) -> bool:
    """Decide whether a non-OK result means "send the same command again".

    Codes 2 and 5 are transient and mean "send it again". Code 4 ("device
    busy") can be a short internal busy, but it also means another host is
    streaming from the unit. ``attempt`` counts how many times this command
    has already been answered with a retryable code.
    """
    # 2 and 5 are transient "try again" conditions.
    if result in (Result.RETRY, Result.NO_MEMORY):
        return attempt < 5
    # 4 can be a short internal busy, but it also means "another PC is
    # streaming from me" -- retry once, then surface it to the caller.
    if result == Result.DEVICE_BUSY:
        return attempt < 1
    return False


class ControlChannel:
    """Talks to one Grael. ``broadcast=True`` sends every datagram to the
    broadcast address instead of the device IP, which the 'IpAd' command
    needs because it must work before the device has a valid address."""

    def __init__(self, address: str, device_id: int, port: int = CONTROL_PORT,
                 broadcast: bool = False, broadcast_addr: str = "255.255.255.255",
                 timeout: float = 6.0, retransmit: float = RETRANSMIT_S):
        """Open the socket; nothing is sent yet."""
        self.address = address
        self.device_id = device_id
        self.port = port
        self.broadcast = broadcast
        self.broadcast_addr = broadcast_addr
        self.timeout = timeout
        self.retransmit = retransmit
        self._lock = threading.Lock()
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if broadcast:
            self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        self._sock.bind(("", 0))

    @property
    def destination(self) -> Tuple[str, int]:
        """Address to which commands are sent."""
        return (self.broadcast_addr if self.broadcast else self.address, self.port)

    def request(self, packet: bytes, check: bool = True) -> Reply:
        """Send ``packet`` and wait for the matching reply."""
        opcode = int.from_bytes(packet[8:12], "little")
        with self._lock:
            deadline = time.monotonic() + self.timeout
            busy_attempts = 0
            while True:
                self._sock.sendto(packet, self.destination)
                log.debug("-> %s %s", self.destination, packet.hex())
                reply = self._wait(opcode, min(deadline, time.monotonic() + self.retransmit))
                if reply is None:
                    if time.monotonic() >= deadline:
                        raise CommandTimeout(f"no reply to opcode 0x{opcode:08X} from {self.address}")
                    continue
                if reply.ok or not should_retry(reply.result, busy_attempts):
                    break
                busy_attempts += 1
                if time.monotonic() >= deadline:
                    break
                time.sleep(self.retransmit)
        if check and not reply.ok:
            raise CommandError(reply)
        return reply

    def _wait(self, opcode: int, until: float) -> Optional[Reply]:
        """Return the reply to ``opcode``, or ``None`` if there is none until the given time."""
        while True:
            remaining = until - time.monotonic()
            if remaining <= 0:
                return None
            self._sock.settimeout(remaining)
            try:
                data, src = self._sock.recvfrom(2048)
            except socket.timeout:
                return None
            log.debug("<- %s %s", src, data.hex())
            try:
                reply = parse_reply(data)
            except ProtocolError as exc:
                log.debug("ignoring datagram from %s: %s", src, exc)
                continue
            if reply.opcode == opcode and reply.device_id == self.device_id:
                return reply

    def close(self) -> None:
        """Close the socket."""
        self._sock.close()

    def __enter__(self):
        """Open on entering a ``with`` block."""
        return self

    def __exit__(self, *exc):
        """Close on leaving the ``with`` block."""
        self.close()
