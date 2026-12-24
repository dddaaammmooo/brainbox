"""Tests for :class:`acquisition._rows.RowStreamDevice` with a device that is fed by the test."""

from __future__ import annotations

import queue
import time
from typing import Any

import numpy as np
import pytest

from acquisition import ChannelConfig, ChannelInfo, DeviceCapabilities, DeviceConfigurationError
from acquisition._rows import RowStreamDevice
from acquisition.types import DeviceTimeoutError
from device_contract import check_silent_link


class FedDevice(RowStreamDevice):
    """Two channels at 100 Hz in blocks of four samples, with messages put in a queue by the test.

    Attributes:
        inbox: Arguments for :meth:`_add_rows`, one tuple for each message.
    """

    def __init__(self, **options: Any) -> None:
        """Create the device; ``options`` replace its normal settings."""
        super().__init__("Fed", **{"sample_rate": 100, "samples_per_block": 4, **options})
        self.inbox: queue.SimpleQueue[tuple[Any, ...]] = queue.SimpleQueue()

    @property
    def capabilities(self) -> DeviceCapabilities:
        """Return two channels."""
        channels = {i: ChannelInfo(i, f"Ch{i}", "eeg", "V", (100,)) for i in range(2)}
        return DeviceCapabilities("Test", "Fed", channels, (100,), blocks_per_second=25)

    def _receive_rows(self, deadline: float) -> None:
        """Take the next message from the queue."""
        try:
            message = self.inbox.get(timeout=max(0.0, deadline - time.monotonic()))
        except queue.Empty:
            raise TimeoutError("nothing in the inbox") from None
        self._add_rows(*message)


class SilentAboutLosses(FedDevice):
    """The same device without any numbering."""

    COUNTS_LOSSES = False  # its messages carry no numbers


def ramp(first: int, count: int) -> list[list[float]]:
    """Return ``count`` rows; channel 0 counts up from ``first``, channel 1 holds the negative."""
    return [[n, -n] for n in range(first, first + count)]


def acquiring(kind: type[FedDevice] = FedDevice, channels: tuple[int, ...] = (0, 1)) -> FedDevice:
    """Return a device that is acquiring some of its channels."""
    device = kind()
    device.connect()
    device.configure([ChannelConfig(i, f"Ch{i}", 100) for i in channels])
    device.start_acquisition()
    return device


def test_messages_of_any_size_become_blocks_of_one_size() -> None:
    """Blocks are cut from the rows without regard to how they arrived, for the enabled channels only."""
    device = acquiring(channels=(1,))
    for first, count in ((0, 3), (3, 0), (3, 6), (9, 3)):
        device.inbox.put((ramp(first, count),))
    blocks = [device.read_block() for _ in range(3)]
    assert [block.channels[1].tolist() for block in blocks] == [
        [0, -1, -2, -3],
        [-4, -5, -6, -7],
        [-8, -9, -10, -11],
    ]
    assert [set(block.channels) for block in blocks] == [{1}] * 3
    assert [block.sample_rate for block in blocks] == [100] * 3


def test_lost_rows_keep_their_place_and_are_counted() -> None:
    """A gap can span blocks, and it can be reported without any rows after it."""
    device = acquiring()
    device.inbox.put((ramp(0, 2),))
    device.inbox.put(((), 3))
    device.inbox.put((ramp(6, 2), 1))
    first, second = device.read_block(), device.read_block()
    np.testing.assert_array_equal(first.channels[0], [0, 1, np.nan, np.nan])
    np.testing.assert_array_equal(second.channels[1], [np.nan, np.nan, -6, -7])
    assert first.metadata == {"dropped_samples": 2, "dropped_samples_total": 2}
    assert second.metadata == {"dropped_samples": 2, "dropped_samples_total": 4}


def test_block_in_which_everything_was_lost() -> None:
    """It has its full length, and nothing in it."""
    device = acquiring()
    device.inbox.put((ramp(4, 4), 4))
    block = device.read_block()
    assert np.isnan(block.channels[0]).all() and len(block.channels[1]) == 4
    assert device.read_block().channels[0].tolist() == [4, 5, 6, 7]


def test_markers_stay_with_their_samples() -> None:
    """Positions count from the first row of the message, behind the gap before it."""
    device = acquiring()
    device.inbox.put((ramp(0, 3), 0, [(0, 5, "first"), (2, 6, "third")]))
    device.inbox.put((ramp(4, 8), 1, [(0, 7, "after the gap"), (7, 8, "last")]))
    events = [[(e.sample_index, e.value, e.label) for e in device.read_block().triggers] for _ in range(3)]
    assert events == [[(0, 5, "first"), (2, 6, "third")], [(0, 7, "after the gap")], [(3, 8, "last")]]


def test_device_without_numbering_does_not_claim_that_nothing_was_lost() -> None:
    """The loss counts are absent instead of zero."""
    device = acquiring(SilentAboutLosses)
    device.inbox.put((ramp(0, 4),))
    assert device.read_block().metadata == {}


def test_timeout_keeps_what_had_arrived_and_a_restart_does_not() -> None:
    """Waiting can be continued; a new acquisition begins with new samples and new markers."""
    device = acquiring()
    device.inbox.put((ramp(0, 3), 0, [(1, 9, "old")]))
    check_silent_link(device, timeout_s=0.05)
    device.inbox.put((ramp(3, 2),))
    assert device.read_block().channels[0].tolist() == [0, 1, 2, 3]
    device.inbox.put((ramp(5, 1), 0, [(0, 9, "old")]))
    with pytest.raises(DeviceTimeoutError):
        device.read_block(timeout_s=0.05)
    device.stop_acquisition()
    device.start_acquisition()
    device.inbox.put((ramp(100, 4),))
    block = device.read_block()
    assert block.channels[0].tolist() == [100, 101, 102, 103]
    assert (block.triggers, block.metadata["dropped_samples_total"]) == ([], 0)


@pytest.mark.parametrize("wrong", [{"samples_per_block": 0}, {"sample_rate": 0}])
def test_impossible_block_settings_are_refused(wrong: dict[str, float]) -> None:
    """The message names the device and the settings."""
    with pytest.raises(DeviceConfigurationError, match="Fed: samples_per_block and sample_rate"):
        FedDevice(**wrong)


def test_smallest_block_settings_are_accepted() -> None:
    """A block can be a single sample, and a device can be slower than 1 Hz."""
    FedDevice(samples_per_block=1, sample_rate=0.5)
