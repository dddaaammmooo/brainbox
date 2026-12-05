"""Shared serial and TCP stream I/O helpers for direct hardware adapters."""

from __future__ import annotations

import socket
from typing import Any

from .types import DeviceConnectionError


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
