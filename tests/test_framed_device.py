"""Tests for :class:`acquisition._framed.FramedStreamDevice` with a small made-up device."""

from __future__ import annotations

import socket
import struct
import threading
import time
from collections.abc import Iterator
from typing import Any

import numpy as np
import pytest
from numpy.typing import NDArray

from acquisition import (
    ChannelConfig,
    ChannelInfo,
    DeviceCapabilities,
    DeviceConfigurationError,
    DeviceConnectionError,
    DeviceTimeoutError,
)
from acquisition._framed import FramedStreamDevice
from device_contract import check_every_rate, check_lifecycle, check_silent_link
from loopback import LoopbackServer, serve


class TinyDevice(FramedStreamDevice):
    """Two channels at 100 Hz: start byte, counter, two 16-bit values, end byte."""

    FRAME_SIZE = 7  # bytes
    COUNTER_MODULUS = 256  # one byte

    def __init__(self, **options: Any) -> None:
        """Create the device with blocks of five samples."""
        settings: dict[str, Any] = {
            "sample_rate": 100,
            "samples_per_block": 5,
            "serial_port": None,
            "baudrate": 9600,
            "host": None,
            "port": 0,
            "timeout_s": 1.0,
        }
        super().__init__("Tiny", **{**settings, **options})

    @property
    def capabilities(self) -> DeviceCapabilities:
        """Return two channels."""
        channels = {i: ChannelInfo(i, f"Ch{i}", "eeg", "V", (100,)) for i in range(2)}
        return DeviceCapabilities("Test", "Tiny", channels, (100,), blocks_per_second=20)

    def _is_frame(self, data: bytes) -> bool:
        """Check the start and end byte."""
        return data[0] == 0xA5 and data[-1] == 0x5A

    def _decode_row(self, frame: bytes) -> tuple[int, NDArray[np.float64]]:
        """Return the counter and both values."""
        return frame[1], np.array(struct.unpack(">hh", frame[2:6]), dtype=np.float64)


def frames(first: int, count: int) -> bytes:
    """Return consecutive frames; channel 0 repeats the number, channel 1 its negative."""
    return b"".join(struct.pack(">BBhhB", 0xA5, n % 256, n, -n, 0x5A) for n in range(first, first + count))


def endless_frames(connection: socket.socket, closing: threading.Event) -> None:
    """Play a device that sends all the time, at ten times the real speed."""
    for first in range(0, 10**6, 5):
        connection.sendall(frames(first, 5))
        if closing.wait(0.005):
            break


@pytest.fixture
def server() -> Iterator[LoopbackServer]:
    """Yield a server on which the test itself plays the device."""
    with serve() as server:
        yield server


def acquiring(server: LoopbackServer, channels: tuple[int, ...] = (0, 1)) -> TinyDevice:
    """Return a device that is connected to ``server`` and acquiring."""
    device = TinyDevice(**server.options)
    device.connect()
    device.configure([ChannelConfig(i, f"Ch{i}", 100) for i in channels])
    device.start_acquisition()
    return device


def test_framed_device_passes_the_driver_contract() -> None:
    """A driver that only describes its frames gets the whole life cycle right."""
    with serve(endless_frames) as server:
        blocks = check_lifecycle(TinyDevice(**server.options))
        with TinyDevice(**server.options) as device:
            check_every_rate(device)
    assert blocks[1].channels[0][0] - blocks[0].channels[0][0] == 5
    assert np.array_equal(blocks[0].channels[1], -blocks[0].channels[0])


def test_silent_device_times_out_and_keeps_what_had_arrived(server: LoopbackServer) -> None:
    """Samples received before a timeout are part of the next block."""
    with acquiring(server) as device:
        server.send(frames(10, 3))
        check_silent_link(device, timeout_s=0.1)
        server.send(frames(13, 3))
        assert device.read_block(timeout_s=1.0).channels[0].tolist() == [10, 11, 12, 13, 14]


def test_lost_frames_leave_gaps_of_the_right_length(server: LoopbackServer) -> None:
    """Samples keep their place in time; the counter wraps without a false alarm."""
    with acquiring(server, (1,)) as device:
        server.send(frames(253, 2) + frames(257, 6))
        first, second = device.read_block(), None
        server.send(frames(263, 3))
        second = device.read_block()
    np.testing.assert_array_equal(first.channels[1], [-253, -254, np.nan, np.nan, -257])
    assert first.metadata == {"dropped_samples": 2, "dropped_samples_total": 2}
    assert second.channels[1].tolist() == [-258, -259, -260, -261, -262]
    assert second.metadata == {"dropped_samples": 0, "dropped_samples_total": 2}


def test_gap_longer_than_a_block_gives_blocks_without_data(server: LoopbackServer) -> None:
    """Every block has its full length even if nothing in it was received."""
    with acquiring(server) as device:
        server.send(frames(0, 5) + frames(17, 5))
        blocks = [device.read_block() for _ in range(4)]
    assert np.isnan(blocks[1].channels[0]).all() and np.isnan(blocks[2].channels[0]).all()
    np.testing.assert_array_equal(blocks[3].channels[0], [np.nan, np.nan, 17, 18, 19])
    assert [block.metadata["dropped_samples"] for block in blocks] == [0, 5, 5, 2]


def test_data_from_before_the_start_is_discarded(server: LoopbackServer) -> None:
    """A device that sends all the time does not deliver old samples, nor count a gap for them."""
    device = TinyDevice(**server.options)
    with device:
        device.configure([ChannelConfig(0, "Ch0", 100)])
        server.send(frames(0, 7))
        time.sleep(0.05)
        for first in (50, 90):
            device.start_acquisition()
            server.send(frames(first, 6))
            block = device.read_block()
            assert block.channels[0].tolist() == list(range(first, first + 5))
            assert block.metadata["dropped_samples_total"] == 0
            device.stop_acquisition()


def test_unfinished_block_does_not_survive_a_restart(server: LoopbackServer) -> None:
    """Samples of a block that never became complete are not part of the next acquisition."""
    with acquiring(server) as device:
        server.send(frames(10, 4))
        with pytest.raises(DeviceTimeoutError):
            device.read_block(timeout_s=0.1)
        device.stop_acquisition()
        device.start_acquisition()
        server.send(frames(80, 6))
        assert device.read_block().channels[0].tolist() == [80, 81, 82, 83, 84]


def test_disconnecting_closes_the_connection(server: LoopbackServer) -> None:
    """The device's side sees the end of the connection, so it can accept another."""
    device = acquiring(server)
    connection = server.connection
    device.disconnect()
    assert connection.recv(1) == b""


def test_blocks_can_be_as_short_as_one_sample(server: LoopbackServer) -> None:
    """The smallest block size is one."""
    device = TinyDevice(samples_per_block=1, **server.options)
    with device:
        device.configure([ChannelConfig(0, "Ch0", 100)])
        device.start_acquisition()
        server.send(frames(3, 3))
        assert [device.read_block().channels[0].tolist() for _ in range(2)] == [[3], [4]]


def test_closed_connection_is_reported_and_can_be_reopened(server: LoopbackServer) -> None:
    """After the other side has gone, reads fail with a connection error, and connect() works again."""
    device = acquiring(server)
    server.send(frames(0, 6))
    device.read_block()
    server.hang_up()
    with pytest.raises(DeviceConnectionError):
        device.read_block()
    device.disconnect()
    with pytest.raises(ConnectionError, match="Tiny is not connected"):
        device._stream.discard_input()
    device.connect()
    device.start_acquisition()
    server.send(frames(0, 6))
    assert device.read_block().sequence == 0
    assert server.connections == 2
    device.disconnect()


def test_serial_settings_are_passed_on() -> None:
    """Without a host, the serial port is used."""
    device = TinyDevice(serial_port="COM99", baudrate=57600)
    with pytest.raises(DeviceConnectionError):
        device.connect()


@pytest.mark.parametrize("options", [{"samples_per_block": 0}, {"sample_rate": 0}])
def test_impossible_block_settings_are_refused(options: dict[str, int]) -> None:
    """Mistakes in the constructor's options are reported at once."""
    with pytest.raises(DeviceConfigurationError, match="must be positive"):
        TinyDevice(**options)


def test_timeout_is_an_error_even_without_any_data(server: LoopbackServer) -> None:
    """The first read of a silent device raises the documented exception."""
    with acquiring(server) as device, pytest.raises(DeviceTimeoutError):
        device.read_block(timeout_s=0.05)
