"""Shared serial and TCP stream I/O helpers for direct hardware adapters."""

from __future__ import annotations

import socket
import time
from collections.abc import Callable
from typing import Any

from .types import DeviceConnectionError, DeviceTimeoutError

#: Longest single wait on a serial port in seconds; a deadline is checked at least this often.
_SERIAL_POLL_S: float = 0.05


class ByteStream:
    """Buffered byte stream from a device on a TCP socket or a serial port.

    Every read has one deadline for the whole call. Bytes that arrived before a timeout stay in the
    buffer, so the caller can simply try again and continues where it was.

    Attributes:
        position: Number of bytes handed out or discarded since the stream was opened. A stream
            without markers can only be kept in step by counting.
    """

    def __init__(self, io_object: Any, label: str, *, is_socket: bool) -> None:
        """Wrap a connection that is already open.

        Args:
            io_object: Connected ``socket.socket``, or a ``serial.Serial`` with a short timeout.
            label: Human-readable device label for error messages.
            is_socket: ``True`` for a socket, ``False`` for a serial port.
        """
        self._io = io_object
        self._label = label
        self._is_socket = is_socket
        self._buffer = bytearray()
        self._in_step = False
        self.position = 0

    @classmethod
    def open(
        cls,
        label: str,
        *,
        serial_port: str | None = None,
        baudrate: int = 115200,
        host: str | None = None,
        port: int = 0,
        timeout_s: float = 5.0,
    ) -> ByteStream:
        """Connect to a serial port, or to a TCP server if ``host`` is given.

        Args:
            label: Human-readable device label for error messages.
            serial_port: Serial device path (e.g., ``"COM3"`` or ``"/dev/ttyUSB0"``).
            baudrate: Serial baud rate.
            host: TCP host name or address.
            port: TCP port number.
            timeout_s: Longest time to wait for the TCP connection in seconds.

        Raises:
            DeviceConnectionError: If neither endpoint is given or opening it fails.
        """
        if host is not None:
            try:
                return cls(socket.create_connection((host, port), timeout=timeout_s), label, is_socket=True)
            except OSError as exc:
                raise DeviceConnectionError(f"{label}: cannot connect to {host}:{port}: {exc}") from exc
        if serial_port is None:
            raise DeviceConnectionError(f"{label}: specify a serial port or a TCP host")
        try:
            import serial  # type: ignore[import-not-found,import-untyped,unused-ignore]
        except ImportError as exc:
            raise DeviceConnectionError(
                f"{label}: serial connections need pyserial (pip install pyserial)"
            ) from exc
        try:
            return cls(serial.Serial(serial_port, baudrate, timeout=_SERIAL_POLL_S), label, is_socket=False)
        except (OSError, ValueError) as exc:
            raise DeviceConnectionError(f"{label}: cannot open {serial_port}: {exc}") from exc

    def close(self) -> None:
        """Close the connection and forget everything received; closing twice is harmless."""
        io_object, self._io = self._io, None
        self._buffer.clear()
        if io_object is not None:
            io_object.close()

    def write(self, data: bytes) -> None:
        """Send all of ``data``.

        Raises:
            DeviceConnectionError: If the stream is closed or the connection is lost.
        """
        if self._io is None:
            raise DeviceConnectionError(f"{self._label} is not connected")
        try:
            if self._is_socket:
                self._io.settimeout(5.0)
                self._io.sendall(data)
            else:
                self._io.write(data)
        except OSError as exc:
            raise DeviceConnectionError(f"{self._label}: sending failed: {exc}") from exc

    def discard_input(self, quiet_s: float = 0.0, limit_s: float = 1.0) -> int:
        """Drop everything received so far.

        Args:
            quiet_s: Also drop what still arrives, until nothing has for this many seconds. Use it after
                telling a device to stop, because data is then still on its way.
            limit_s: Stop after this many seconds even if the device keeps sending.

        Returns:
            Number of bytes dropped.
        """
        dropped = len(self._buffer)
        self._buffer.clear()
        self._in_step = False
        last_arrival = time.monotonic()
        give_up = last_arrival + limit_s
        while time.monotonic() < give_up:
            chunk = self._receive(65536, quiet_s)
            if chunk:
                dropped += len(chunk)
                last_arrival = time.monotonic()
            elif time.monotonic() - last_arrival >= quiet_s:
                break
        self.position += dropped
        return dropped

    def read(self, nbytes: int, deadline: float) -> bytes:
        """Read exactly ``nbytes``.

        Args:
            nbytes: Number of bytes to return.
            deadline: Latest time to return, on the clock of ``time.monotonic()``.

        Raises:
            DeviceTimeoutError: If they do not all arrive in time. Nothing is lost.
            DeviceConnectionError: If the stream is closed or the connection is lost.
        """
        self._fill(nbytes, deadline)
        return self._take(nbytes)

    def read_until(self, marker: bytes, deadline: float) -> bytes:
        """Read up to and including the next ``marker``, such as the end of a text reply.

        Args:
            marker: Bytes that end the reply.
            deadline: Latest time to return, on the clock of ``time.monotonic()``.

        Raises:
            DeviceTimeoutError: If the marker does not arrive in time. Nothing is lost.
            DeviceConnectionError: If the stream is closed or the connection is lost.
        """
        while (at := self._buffer.find(marker)) < 0:
            self._fill(len(self._buffer) + 1, deadline)
        return self._take(at + len(marker))

    def read_frame(self, size: int, is_frame: Callable[[bytes], bool], deadline: float) -> bytes:
        """Read the next fixed-size frame, skipping bytes that do not belong to one.

        Bytes inside a frame can look like the start of another. When the reader is out of step, which
        includes the start of the stream, it therefore accepts a frame only if a second one follows.

        Args:
            size: Frame length in bytes.
            is_frame: Tells whether ``size`` bytes are a valid frame.
            deadline: Latest time to return, on the clock of ``time.monotonic()``.

        Raises:
            DeviceTimeoutError: If no complete frame arrives in time. Nothing is lost.
            DeviceConnectionError: If the stream is closed or the connection is lost.
        """
        while True:
            self._fill(size, deadline)
            if is_frame(bytes(self._buffer[:size])):
                if not self._in_step:
                    self._fill(2 * size, deadline)
                    self._in_step = is_frame(bytes(self._buffer[size : 2 * size]))
                if self._in_step:
                    return self._take(size)
            self._in_step = False
            self._take(1)

    def _take(self, nbytes: int) -> bytes:
        """Remove and return the first ``nbytes`` of the buffer."""
        data = bytes(self._buffer[:nbytes])
        del self._buffer[:nbytes]
        self.position += nbytes
        return data

    def _fill(self, nbytes: int, deadline: float) -> None:
        """Receive until the buffer holds at least ``nbytes``."""
        while len(self._buffer) < nbytes:
            remaining = deadline - time.monotonic()
            chunk = self._receive(max(4096, nbytes - len(self._buffer)), max(0.0, remaining))
            if chunk:
                self._buffer += chunk
            elif remaining <= 0:
                raise DeviceTimeoutError(f"{self._label}: timed out waiting for data")

    def _receive(self, limit: int, wait_s: float) -> bytes:
        """Return up to ``limit`` bytes as soon as some are there, or none after ``wait_s`` at the latest."""
        if self._io is None:
            raise DeviceConnectionError(f"{self._label} is not connected")
        try:
            if not self._is_socket:
                waiting = self._io.in_waiting
                if not waiting and wait_s <= 0:
                    return b""
                # Waits for the first byte only, for _SERIAL_POLL_S at the longest.
                return bytes(self._io.read(min(limit, max(1, waiting))))
            self._io.settimeout(wait_s)
            chunk = self._io.recv(limit)
        except (BlockingIOError, TimeoutError, socket.timeout):
            return b""
        except OSError as exc:
            raise DeviceConnectionError(f"{self._label}: connection lost: {exc}") from exc
        if not chunk:
            raise DeviceConnectionError(f"{self._label}: the other side closed the connection")
        return bytes(chunk)


def open_stream(
    serial_port: str | None,
    baudrate: int,
    tcp_host: str | None,
    tcp_port: int,
    timeout_s: float,
    label: str,
) -> tuple[Any, bool]:
    """Open either a TCP socket or a ``pyserial`` serial port for a direct adapter.

    Args:
        serial_port: Serial device path (e.g., ``"COM3"`` or ``"/dev/ttyUSB0"``).
        baudrate: Serial baud rate.
        tcp_host: Optional TCP host (alternative to ``serial_port``).
        tcp_port: TCP port number.
        timeout_s: Socket or serial timeout in seconds.
        label: Human-readable device label for error messages.

    Returns:
        Tuple of ``(io_object, is_socket)``.

    Raises:
        DeviceConnectionError: If neither endpoint is given or opening fails.
    """
    if tcp_host is not None:
        try:
            sock = socket.create_connection((tcp_host, tcp_port), timeout=timeout_s)
            sock.settimeout(timeout_s)
            return sock, True
        except OSError as exc:
            raise DeviceConnectionError(f"{label} TCP connect failed: {exc}") from exc
    if serial_port is not None:
        try:
            import serial  # type: ignore[import-not-found]
        except ImportError as exc:
            raise DeviceConnectionError(
                f"pyserial is required for {label} serial connections (pip install pyserial)"
            ) from exc
        try:
            return serial.Serial(serial_port, baudrate, timeout=timeout_s), False
        except Exception as exc:
            raise DeviceConnectionError(f"{label} serial open failed: {exc}") from exc
    raise DeviceConnectionError(f"Specify either serial_port or tcp_host for {label}")


def read_exact(io_obj: Any, is_socket: bool, nbytes: int, label: str) -> bytes:
    """Read exactly ``nbytes`` from a socket or serial stream.

    Args:
        io_obj: Open socket or serial object.
        is_socket: ``True`` for TCP socket, ``False`` for serial port.
        nbytes: Exact number of bytes to read.
        label: Human-readable device label for error messages.

    Returns:
        Byte string of length ``nbytes``.

    Raises:
        DeviceConnectionError: If the stream is disconnected or closes early.
    """
    if io_obj is None:
        raise DeviceConnectionError(f"{label} is not connected")
    buf = bytearray()
    while len(buf) < nbytes:
        chunk = io_obj.recv(nbytes - len(buf)) if is_socket else io_obj.read(nbytes - len(buf))
        if not chunk:
            raise DeviceConnectionError(f"{label} stream closed unexpectedly")
        buf.extend(chunk)
    return bytes(buf)
