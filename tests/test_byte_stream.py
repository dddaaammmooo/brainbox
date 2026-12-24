"""Tests for :class:`acquisition._io.ByteStream` on loopback sockets and a stand-in for pyserial."""

from __future__ import annotations

import socket
import sys
import threading
import time
import types
from collections.abc import Iterator
from typing import Any

import pytest

from acquisition import DeviceConnectionError, DeviceTimeoutError
from acquisition._io import ByteStream


def soon(seconds: float = 5.0) -> float:
    """Return a deadline that is reached only if something is wrong."""
    return time.monotonic() + seconds


class FakeSerialPort:
    """The part of ``serial.Serial`` that drivers use, connected to a buffer instead of a cable.

    Attributes:
        settings: Port name and baud rate that it was opened with.
        timeout: Longest time in seconds that a read waits.
        waiting: Bytes that the "device" has sent.
        sent: Bytes that were written to the "device".
        failure: Exception raised by every call while it is set.
        closed: Whether :meth:`close` was called.
    """

    def __init__(self, port: str = "COM1", baudrate: int = 9600, timeout: float | None = None) -> None:
        """Open the port, which always exists."""
        self.settings = (port, baudrate)
        self.timeout = timeout
        self.waiting = bytearray()
        self.sent = bytearray()
        self.failure: Exception | None = None
        self.closed = False

    @property
    def in_waiting(self) -> int:
        """Return the number of bytes that can be read without waiting."""
        if self.failure is not None:
            raise self.failure
        return len(self.waiting)

    def read(self, size: int = 1) -> bytes:
        """Return up to ``size`` bytes; wait for ``timeout`` seconds if there are fewer."""
        if len(self.waiting) < size:
            time.sleep(self.timeout or 0)
        data = bytes(self.waiting[:size])
        del self.waiting[:size]
        return data

    def write(self, data: bytes) -> int:
        """Record ``data``."""
        if self.failure is not None:
            raise self.failure
        self.sent += data
        return len(data)

    def close(self) -> None:
        """Remember that the port was closed."""
        self.closed = True


class Peer:
    """The device's end of the link, for either transport.

    Attributes:
        stream: The driver's end.
        send: Function that sends bytes to the driver.
        port: The serial port if there is one.
    """

    def __init__(self, stream: ByteStream, send: Any, port: FakeSerialPort | None = None) -> None:
        """Store both ends."""
        self.stream, self.send, self.port = stream, send, port


@pytest.fixture(params=["socket", "serial"])
def peer(request: pytest.FixtureRequest) -> Iterator[Peer]:
    """Yield a link on each kind of transport."""
    if request.param == "serial":
        port = FakeSerialPort(timeout=0.01)
        yield Peer(ByteStream(port, "Test", is_socket=False), port.waiting.extend, port)
        return
    ours, theirs = socket.socketpair()
    with ours, theirs:
        yield Peer(ByteStream(ours, "Test", is_socket=True), theirs.sendall)


# --- Reading -----------------------------------------------------------------


def test_read_joins_what_arrives_in_pieces(peer: Peer) -> None:
    """A read returns the bytes asked for, however they were split, and leaves the rest."""
    peer.send(b"abc")
    assert peer.stream.read(2, soon()) == b"ab"
    peer.send(b"defg")
    assert peer.stream.read(4, soon()) == b"cdef"
    assert peer.stream.position == 6
    assert peer.stream.read(1, soon()) == b"g"


def test_timeout_ends_in_time_and_loses_nothing(peer: Peer) -> None:
    """After a timeout, the next read continues with the bytes that had already arrived."""
    peer.send(b"abc")
    began = time.monotonic()
    with pytest.raises(DeviceTimeoutError, match="Test"):
        peer.stream.read(4, began + 0.1)
    assert 0.09 < time.monotonic() - began < 1.0
    peer.send(b"d")
    assert peer.stream.read(4, soon()) == b"abcd"


def test_deadline_in_the_past_still_returns_what_is_there(peer: Peer) -> None:
    """Data that has arrived is never refused for being late."""
    peer.send(b"abcd")
    time.sleep(0.05)
    assert peer.stream.read(4, 0.0) == b"abcd"
    with pytest.raises(DeviceTimeoutError):
        peer.stream.read(1, 0.0)


def test_read_until_returns_the_marker_and_keeps_the_rest(peer: Peer) -> None:
    """A text reply ends with its marker, also if that arrives in two pieces."""
    peer.send(b"v3.1.2 $")
    with pytest.raises(DeviceTimeoutError):
        peer.stream.read_until(b"$$$", time.monotonic() + 0.05)
    peer.send(b"$$\x0a")
    assert peer.stream.read_until(b"$$$", soon()) == b"v3.1.2 $$$"
    assert peer.stream.read(1, soon()) == b"\x0a"


def test_large_reads_are_not_limited_by_the_buffer(peer: Peer) -> None:
    """Requests larger than one receive call are completed."""
    data = bytes(range(256)) * 64
    peer.send(data)
    assert peer.stream.read(len(data), soon()) == data


# --- Frames -------------------------------------------------------------------


def frame(number: int) -> bytes:
    """Return a four-byte frame: start byte, number, inverted number, end byte."""
    return bytes([0xA0, number, 255 - number, 0xC0])


def is_frame(data: bytes) -> bool:
    """Check only the start and end byte, as many devices allow no more."""
    return data[0] == 0xA0 and data[3] == 0xC0


def test_frames_are_found_behind_rubbish(peer: Peer) -> None:
    """Bytes before the first frame are skipped and counted in ``position``."""
    peer.send(b"\x01\x02\x03" + frame(1) + frame(2) + frame(3))
    assert [peer.stream.read_frame(4, is_frame, soon()) for _ in range(3)] == [frame(1), frame(2), frame(3)]
    assert peer.stream.position == 15


def test_false_start_inside_a_frame_is_not_believed(peer: Peer) -> None:
    """A piece that looks like a frame but has no frame after it is skipped."""
    decoy = bytes([0xA0, 0xA0, 1, 0xC0])
    assert is_frame(decoy)
    peer.send(decoy + b"\x55" + frame(7) + frame(8))
    assert peer.stream.read_frame(4, is_frame, soon()) == frame(7)


def test_reader_gets_back_in_step_after_lost_bytes(peer: Peer) -> None:
    """A damaged frame costs that frame only."""
    peer.send(frame(1) + frame(2) + frame(3)[:2] + frame(4) + frame(5))
    got = [peer.stream.read_frame(4, is_frame, soon()) for _ in range(4)]
    assert got == [frame(1), frame(2), frame(4), frame(5)]


def test_false_start_after_lost_bytes_is_not_believed_either(peer: Peer) -> None:
    """A reader that was in step becomes as careful as at the start once a frame is damaged."""
    decoy = bytes([0xA0, 0xA0, 1, 0xC0])
    peer.send(frame(1) + frame(2) + b"\x55" + decoy + b"\x55" + frame(3) + frame(4))
    assert [peer.stream.read_frame(4, is_frame, soon()) for _ in range(3)] == [frame(1), frame(2), frame(3)]


def test_frame_in_step_needs_no_successor(peer: Peer) -> None:
    """Once in step, a frame is delivered at once; a single first frame waits for the second."""
    peer.send(frame(1))
    with pytest.raises(DeviceTimeoutError):
        peer.stream.read_frame(4, is_frame, time.monotonic() + 0.05)
    peer.send(frame(2))
    assert peer.stream.read_frame(4, is_frame, soon()) == frame(1)
    assert peer.stream.read_frame(4, is_frame, soon()) == frame(2)
    peer.stream.discard_input()
    peer.send(frame(3))
    with pytest.raises(DeviceTimeoutError):
        peer.stream.read_frame(4, is_frame, time.monotonic() + 0.05)


# --- Discarding ----------------------------------------------------------------


def test_discard_drops_buffered_and_waiting_bytes(peer: Peer) -> None:
    """Both what was read ahead and what waits in the operating system go."""
    peer.send(b"abc")
    peer.stream.read(1, soon())
    peer.send(b"def")
    time.sleep(0.05)
    assert peer.stream.discard_input() == 5
    assert peer.stream.position == 6
    peer.send(b"x")
    assert peer.stream.read(1, soon()) == b"x"


def test_discard_waits_for_silence_but_not_forever(peer: Peer) -> None:
    """With a quiet time, late bytes go too; a device that never stops cannot block the caller."""
    receive = peer.stream._receive
    chunks = [b"abc", b"", b"def"]
    link: Any = peer.stream
    link._receive = lambda limit, wait_s: chunks.pop(0) if chunks else receive(limit, wait_s)
    assert peer.stream.discard_input(quiet_s=0.1) == 6
    link._receive = lambda limit, wait_s: b"x"
    began = time.monotonic()
    peer.stream.discard_input(quiet_s=0.1, limit_s=0.2)
    assert 0.2 <= time.monotonic() - began < 1.0


# --- Writing, closing, and errors ------------------------------------------------


def test_everything_written_reaches_the_device() -> None:
    """Commands are sent completely on both transports."""
    port = FakeSerialPort()
    ByteStream(port, "Test", is_socket=False).write(b"start")
    assert port.sent == b"start"
    ours, theirs = socket.socketpair()
    with ours, theirs:
        ByteStream(ours, "Test", is_socket=True).write(b"start")
        assert theirs.recv(16) == b"start"


def test_long_message_is_sent_completely_to_a_slow_receiver() -> None:
    """Sending waits for the device, even right after a call that did not wait for input."""
    ours, theirs = socket.socketpair()
    received = bytearray()

    def receive_slowly() -> None:
        """Start late, then take everything."""
        time.sleep(0.1)
        while len(received) < 4_000_000:
            received.extend(theirs.recv(1 << 20))

    with ours, theirs:
        stream = ByteStream(ours, "Test", is_socket=True)
        stream.discard_input()
        receiver = threading.Thread(target=receive_slowly, daemon=True)
        receiver.start()
        stream.write(b"x" * 4_000_000)
        receiver.join(5)
    assert len(received) == 4_000_000


def test_closed_stream_says_so(peer: Peer) -> None:
    """Closing twice is harmless; every use afterwards is a connection error, whatever had arrived."""
    peer.send(b"abc")
    peer.stream.read(1, soon())
    peer.stream.close()
    peer.stream.close()
    if peer.port is not None:
        assert peer.port.closed
    for use in (
        lambda: peer.stream.read(1, soon()),
        lambda: peer.stream.write(b"x"),
        peer.stream.discard_input,
    ):
        with pytest.raises(DeviceConnectionError, match="Test is not connected"):
            use()


def test_peer_that_closes_the_connection_is_reported() -> None:
    """The end of a TCP stream is an error, not an endless wait, but complete data is delivered first."""
    ours, theirs = socket.socketpair()
    with ours:
        theirs.sendall(b"ab")
        theirs.close()
        stream = ByteStream(ours, "Test", is_socket=True)
        assert stream.read(2, soon()) == b"ab"
        with pytest.raises(DeviceConnectionError, match="closed the connection"):
            stream.read(1, soon())
        with pytest.raises(DeviceConnectionError, match="sending failed"):
            for _ in range(100):
                stream.write(b"x" * 65536)


def test_unplugged_serial_adapter_is_a_connection_error() -> None:
    """pyserial raises subclasses of OSError when a USB adapter disappears."""
    port = FakeSerialPort()
    port.failure = OSError("device removed")
    stream = ByteStream(port, "Test", is_socket=False)
    with pytest.raises(DeviceConnectionError, match="connection lost: device removed"):
        stream.read(1, soon())
    with pytest.raises(DeviceConnectionError, match="sending failed: device removed"):
        stream.write(b"x")


# --- Opening ------------------------------------------------------------------------


def test_open_connects_to_a_tcp_server() -> None:
    """With a host, the stream is a TCP connection, even if a serial port is given as well."""
    with socket.create_server(("127.0.0.1", 0)) as server:
        stream = ByteStream.open("Test", serial_port="COM1", host="127.0.0.1", port=server.getsockname()[1])
        connection, _ = server.accept()
        with connection:
            connection.sendall(b"hello")
            assert stream.read(5, soon()) == b"hello"
        stream.close()


def test_open_reports_a_refused_connection() -> None:
    """The error names the device and the address."""
    with socket.create_server(("127.0.0.1", 0)) as server:
        port = server.getsockname()[1]
    with pytest.raises(DeviceConnectionError, match=f"Test: cannot connect to 127.0.0.1:{port}"):
        ByteStream.open("Test", host="127.0.0.1", port=port, timeout_s=0.5)


def test_open_needs_an_endpoint() -> None:
    """Neither a port nor a host is a mistake of the caller that gets a clear message."""
    with pytest.raises(DeviceConnectionError, match="specify a serial port or a TCP host"):
        ByteStream.open("Test")


def test_open_uses_pyserial(monkeypatch: pytest.MonkeyPatch) -> None:
    """The port is opened with the given speed and a short timeout, so that deadlines can be kept."""
    monkeypatch.setitem(sys.modules, "serial", types.SimpleNamespace(Serial=FakeSerialPort))
    stream = ByteStream.open("Test", serial_port="COM7", baudrate=57600)
    port = stream._io
    assert port.settings == ("COM7", 57600)
    assert 0 < port.timeout <= 0.1
    port.waiting.extend(b"hello")
    assert stream.read(5, soon()) == b"hello"
    stream.write(b"stop")
    assert port.sent == b"stop"
    assert ByteStream.open("Test", serial_port="COM7")._io.settings == ("COM7", 115200)


def test_open_without_pyserial_says_what_to_install(monkeypatch: pytest.MonkeyPatch) -> None:
    """The missing package is named."""
    monkeypatch.setitem(sys.modules, "serial", None)
    with pytest.raises(DeviceConnectionError, match="pip install pyserial"):
        ByteStream.open("Test", serial_port="COM7")


@pytest.mark.parametrize("failure", [OSError("no such port"), ValueError("bad baud rate")])
def test_open_reports_a_port_that_cannot_be_opened(
    monkeypatch: pytest.MonkeyPatch, failure: Exception
) -> None:
    """Both kinds of error that pyserial raises become a connection error."""

    def fail(*args: Any, **options: Any) -> None:
        """Refuse to open."""
        raise failure

    monkeypatch.setitem(sys.modules, "serial", types.SimpleNamespace(Serial=fail))
    with pytest.raises(DeviceConnectionError, match=f"cannot open COM7: {failure}"):
        ByteStream.open("Test", serial_port="COM7")
