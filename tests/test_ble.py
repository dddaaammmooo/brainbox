"""Tests for :class:`acquisition._ble.BleLink` with simulated Bluetooth devices."""

from __future__ import annotations

import gc
import sys
import threading
import time

import pytest

from acquisition import DeviceConnectionError, DeviceTimeoutError
from acquisition._ble import BleLink
from fake_bleak import BleakError, FakePeripheral, install

DATA = "0000ABCD-0000-1000-8000-00805f9b34fb"  # a characteristic, in mixed case on purpose
COMMAND = "0000abce-0000-1000-8000-00805f9b34fb"  # another one


def soon() -> float:
    """Return a deadline that is reached only if something is wrong."""
    return time.monotonic() + 5.0


@pytest.fixture
def device(monkeypatch: pytest.MonkeyPatch) -> FakePeripheral:
    """Return a device that is within range together with another one."""
    device = FakePeripheral()
    install(monkeypatch, FakePeripheral("Other", "AA:AA:AA:AA:AA:AA"), device)
    return device


def wait_for_arrivals(link: BleLink, count: int) -> None:
    """Wait until the background thread has received some notifications."""
    deadline = soon()
    while link._arrived.qsize() < count:
        assert time.monotonic() < deadline
        time.sleep(0.001)


def test_notifications_arrive_in_order_with_their_characteristic(device: FakePeripheral) -> None:
    """What the device sends is queued until it is read; unsubscribed characteristics stay silent."""
    link = BleLink.open("Test", name_prefix="Test")
    link.subscribe(DATA)
    device.notify(COMMAND, b"nobody listens")
    for n in range(3):
        device.notify(DATA, bytes([n]))
    assert [link.read(soon()) for _ in range(3)] == [(DATA.lower(), bytes([n])) for n in range(3)]
    link.close()


def test_device_is_found_by_address(device: FakePeripheral) -> None:
    """An address selects one device, whatever its name and however the address is written."""
    link = BleLink.open("Test", address="00:11:22:33:44:55".lower(), name_prefix="ignored")
    assert device.connected
    link.close()
    assert not device.connected


def test_commands_reach_the_device(device: FakePeripheral) -> None:
    """Writes go out with or without asking for a confirmation, and a reply can be awaited."""
    device.on_write = lambda characteristic, data: device.notify(DATA, b"re:" + data)
    link = BleLink.open("Test", name_prefix="Test")
    link.subscribe(DATA)
    link.write(COMMAND, b"start")
    link.write(COMMAND, b"stop", response=True)
    assert device.writes == [(COMMAND, b"start", False), (COMMAND, b"stop", True)]
    assert [link.read(soon())[1] for _ in range(2)] == [b"re:start", b"re:stop"]
    link.close()


def test_confirmation_can_be_left_to_the_characteristic(device: FakePeripheral) -> None:
    """``None`` is passed on, which makes bleak use what the characteristic supports."""
    link = BleLink.open("Test", name_prefix="Test")
    link.write(COMMAND, b"go", response=None)
    assert device.writes == [(COMMAND, b"go", None)]
    link.close()


def test_read_times_out_without_losing_anything(device: FakePeripheral) -> None:
    """A silent device costs no more than the time allowed, also if the deadline has passed."""
    link = BleLink.open("Test", name_prefix="Test")
    link.subscribe(DATA)
    began = time.monotonic()
    with pytest.raises(DeviceTimeoutError, match="Test"):
        link.read(began + 0.1)
    assert 0.09 < time.monotonic() - began < 1.0
    device.notify(DATA, b"late")
    wait_for_arrivals(link, 1)
    assert link.read(0.0) == (DATA.lower(), b"late")
    with pytest.raises(DeviceTimeoutError):
        link.read(0.0)
    link.close()


def test_discard_drops_only_what_has_arrived(device: FakePeripheral) -> None:
    """Old notifications go, later ones are delivered."""
    link = BleLink.open("Test", name_prefix="Test")
    link.subscribe(DATA)
    for _ in range(4):
        device.notify(DATA, b"old")
    wait_for_arrivals(link, 4)
    assert link.discard_input() == 4
    device.notify(DATA, b"new")
    assert link.read(soon())[1] == b"new"
    link.close()


def test_lost_connection_is_reported_after_the_last_data(device: FakePeripheral) -> None:
    """Every read after the loss fails at once, also after discarding."""
    link = BleLink.open("Test", name_prefix="Test")
    link.subscribe(DATA)
    device.notify(DATA, b"last")
    device.drop()
    assert link.read(soon())[1] == b"last"
    for _ in range(2):
        with pytest.raises(DeviceConnectionError, match="Test: the device has disconnected"):
            link.read(soon())
        assert link.discard_input() == 0
    with pytest.raises(DeviceConnectionError, match="Not connected"):
        link.write(COMMAND, b"x")
    link.close()


def test_closing_ends_the_background_thread(device: FakePeripheral) -> None:
    """Nothing keeps running after close(), which can be called twice; later use is an error."""
    threads = threading.active_count()
    link = BleLink.open("Test", name_prefix="Test")
    assert threading.active_count() == threads + 1
    link.close()
    link.close()
    assert threading.active_count() == threads
    for use in (lambda: link.read(soon()), lambda: link.write(DATA, b""), lambda: link.subscribe(DATA)):
        with pytest.raises(DeviceConnectionError, match="Test is not connected"):
            use()


def test_missing_device_is_reported(device: FakePeripheral) -> None:
    """The message says what was looked for, and nothing keeps running."""
    threads = threading.active_count()
    with pytest.raises(DeviceConnectionError, match="^Test: no Bluetooth device with address 12:34 found$"):
        BleLink.open("Test", address="12:34")
    with pytest.raises(
        DeviceConnectionError, match='^Test: no Bluetooth device with a name like "Muse" found$'
    ):
        BleLink.open("Test", name_prefix="Muse")
    assert threading.active_count() == threads


@pytest.mark.parametrize("failure", [BleakError("radio is off"), OSError("radio is off")])
def test_errors_of_the_bluetooth_stack_are_connection_errors(
    device: FakePeripheral, failure: Exception
) -> None:
    """bleak raises its own exceptions as well as those of the operating system."""
    threads = threading.active_count()
    device.failures["connect"] = failure
    with pytest.raises(DeviceConnectionError, match="Test: radio is off"):
        BleLink.open("Test", name_prefix="Test")
    assert threading.active_count() == threads


def test_device_that_does_not_answer_is_a_timeout(
    device: FakePeripheral, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Neither connecting nor closing can hang, and the abandoned operations are cleaned up."""
    threads = threading.active_count()
    link = BleLink.open("Test", name_prefix="Test")
    monkeypatch.setattr(BleLink, "_MARGIN_S", 0.2)
    device.failures["connect"] = None
    with pytest.raises(DeviceTimeoutError, match="Test"):
        BleLink.open("Test", name_prefix="Test", timeout_s=0.05)
    device.failures["disconnect"] = None
    with pytest.raises(DeviceTimeoutError):
        link.close()
    link.close()
    assert threading.active_count() == threads
    gc.collect()
    assert caplog.messages == []  # asyncio logs tasks that were destroyed before they ended


def test_bleak_is_an_optional_package(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without it, the error says what to install."""
    monkeypatch.setitem(sys.modules, "bleak", None)
    with pytest.raises(DeviceConnectionError, match=r"Test: Bluetooth needs bleak \(pip install bleak\)"):
        BleLink.open("Test", name_prefix="Test")
