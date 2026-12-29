"""TCP server on this computer that plays the device's side in driver tests."""

from __future__ import annotations

import socket
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager

#: Longest time in seconds to wait for the driver before a test fails.
PATIENCE_S: float = 5.0

#: Plays the device on one connection until it returns, or until the event is set or the socket fails.
Handler = Callable[[socket.socket, threading.Event], None]


class LoopbackServer:
    """Device side of a TCP connection, played by a handler or by the test itself.

    Attributes:
        options: Driver options that lead here: ``host`` and ``port``.
        connections: Number of connections accepted so far.
    """

    def __init__(self, handler: Handler | None = None) -> None:
        """Listen on a free port and accept connections, one after the other, in the background.

        Args:
            handler: Plays the device. Without it, connections stay open, and the test uses
                :meth:`send` and :meth:`receive`.
        """
        self._handler = handler
        self._listener = socket.create_server(("127.0.0.1", 0))
        self._listener.settimeout(0.02)
        self.options = {"host": "127.0.0.1", "port": self._listener.getsockname()[1]}
        self.connections = 0
        self._current: socket.socket | None = None
        self._accepted = threading.Condition()
        self._closing = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        """Accept connections until the server is closed."""
        while not self._closing.is_set():
            try:
                connection, _ = self._listener.accept()
            except socket.timeout:
                continue
            connection.settimeout(PATIENCE_S)
            with self._accepted:
                if self._current is not None:
                    self._current.close()
                self._current = connection
                self.connections += 1
                self._accepted.notify_all()
            if self._handler is not None:
                with connection:
                    try:
                        self._handler(connection, self._closing)
                    except OSError:
                        pass  # the driver has disconnected

    @property
    def connection(self) -> socket.socket:
        """The driver's latest connection; waits for the first one."""
        with self._accepted:
            assert self._accepted.wait_for(lambda: self._current is not None, PATIENCE_S), "nobody connected"
            assert self._current is not None
            return self._current

    def send(self, data: bytes) -> None:
        """Send ``data`` to the driver."""
        self.connection.sendall(data)

    def receive(self, size: int) -> bytes:
        """Return exactly ``size`` bytes from the driver, or fewer if it disconnects."""
        data = b""
        while len(data) < size and (chunk := self.connection.recv(size - len(data))):
            data += chunk
        return data

    def hang_up(self) -> None:
        """Close the current connection, as when the device is switched off."""
        self.connection.close()
        with self._accepted:
            self._current = None

    def close(self) -> None:
        """Stop listening and close everything."""
        self._closing.set()
        self._thread.join(PATIENCE_S)
        self._listener.close()
        if self._current is not None:
            self._current.close()


@contextmanager
def serve(handler: Handler | None = None) -> Iterator[LoopbackServer]:
    """Run a :class:`LoopbackServer` for the length of a ``with`` block."""
    server = LoopbackServer(handler)
    try:
        yield server
    finally:
        server.close()
