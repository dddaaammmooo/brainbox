"""The single TCP connection a host keeps to a Neuvo.

One stream socket to port 4567 with TCP_NODELAY. A refused connection means
another host is already connected. Commands and data share the connection.
"""

import errno
import logging
import socket
import time
from typing import Iterator, List, Optional

from .constants import CONTROL_PORT
from .stream import StreamMessage, StreamParser
from . import packets as P

log = logging.getLogger(__name__)
CLOSE_TIMEOUT_S = 1.0


class DeviceBusy(ConnectionError):
    """Connection refused: another host is already connected."""


class NeuvoLink:
    """TCP connection to an amplifier."""

    def __init__(self, address: str, port: int = CONTROL_PORT, compressed: bool = True,
                 timeout: float = 5.0):
        """Remember the address; :meth:`connect` opens the connection."""
        self.address = address
        self.port = port
        self.timeout = timeout
        self.parser = StreamParser(compressed)
        self._sock: Optional[socket.socket] = None
        self._queue: List[StreamMessage] = []

    @property
    def connected(self) -> bool:
        """Whether the connection is open."""
        return self._sock is not None

    def connect(self) -> None:
        """Open the connection."""
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        s.settimeout(self.timeout)
        try:
            s.connect((self.address, self.port))
        except ConnectionRefusedError as exc:
            s.close()
            raise DeviceBusy(f"{self.address}:{self.port} refused the connection "
                             "(Neuvo already in use, or not listening)") from exc
        except OSError:
            s.close()
            raise
        self._sock = s
        log.debug("connected to %s:%d", self.address, self.port)

    def close(self) -> None:
        """Close the connection after everything sent has arrived."""
        if self._sock is not None:
            sock, self._sock = self._sock, None
            with sock:
                # Closing with unread data resets the connection, and the device may then lose the last
                # commands, such as the one that stops the stream. So wait until it closes its side.
                try:
                    sock.shutdown(socket.SHUT_WR)
                    end = time.monotonic() + CLOSE_TIMEOUT_S
                    while (left := end - time.monotonic()) > 0:
                        sock.settimeout(left)
                        if not sock.recv(65536):
                            break
                except OSError as exc:
                    log.debug("the device did not close the connection cleanly: %s", exc)

    def send(self, data: bytes) -> None:
        """Send a command."""
        if self._sock is None:
            raise ConnectionError("not connected")
        log.debug("-> %s", data.hex())
        self._sock.sendall(data)

    def receive(self, timeout: Optional[float] = None) -> Optional[StreamMessage]:
        """Next complete message, or ``None`` on timeout. Raises
        ``ConnectionError`` when the device closes the connection."""
        if self._queue:
            return self._queue.pop(0)
        if self._sock is None:
            raise ConnectionError("not connected")
        end = time.monotonic() + (self.timeout if timeout is None else timeout)
        while not self._queue:
            left = end - time.monotonic()
            if left <= 0:
                return None
            self._sock.settimeout(left)
            try:
                chunk = self._sock.recv(65536)
            except socket.timeout:
                return None
            except OSError as exc:
                if exc.errno in (errno.ECONNRESET, errno.EPIPE):
                    raise ConnectionError("connection reset by device") from exc
                raise
            if not chunk:
                raise ConnectionError("device closed the connection")
            self._queue.extend(self.parser.feed(chunk))
        return self._queue.pop(0)

    def wait_for(self, msg_type: int, timeout: Optional[float] = None,
                 keep_others: bool = True) -> Optional[StreamMessage]:
        """Wait for a message of ``msg_type``; other messages are kept for
        later :meth:`receive` calls when ``keep_others`` is set."""
        end = time.monotonic() + (self.timeout if timeout is None else timeout)
        held = []
        try:
            while True:
                left = end - time.monotonic()
                if left <= 0:
                    return None
                m = self.receive(left)
                if m is None:
                    return None
                if m.type == msg_type:
                    return m
                if keep_others:
                    held.append(m)
        finally:
            self._queue[:0] = held

    def messages(self, timeout: Optional[float] = None) -> Iterator[StreamMessage]:
        """Yield messages until none arrives within ``timeout``."""
        while True:
            m = self.receive(timeout)
            if m is None:
                return
            yield m

    def __enter__(self):
        """Open on entering a ``with`` block."""
        self.connect()
        return self

    def __exit__(self, *exc):
        """Close on leaving the ``with`` block."""
        self.close()
