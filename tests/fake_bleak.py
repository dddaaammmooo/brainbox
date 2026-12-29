"""Stand-in for the ``bleak`` package that connects drivers to simulated Bluetooth devices."""

from __future__ import annotations

import asyncio
import sys
import types
from collections.abc import Callable
from typing import Any

import pytest


class BleakError(Exception):
    """The base class of bleak's own exceptions."""


class FakePeripheral:
    """A Bluetooth Low Energy device within range.

    Attributes:
        name: Name in its advertisements.
        address: Bluetooth address.
        writes: Everything written to it, as ``(characteristic, data, with_response)``.
        subscribed: Characteristics whose notifications are switched on.
        connected: Whether a client is connected.
        on_write: Called with ``(characteristic, data)`` after each write; it can call :meth:`notify`.
        failures: Exceptions to raise, by the name of the client's method; ``None`` makes it hang.
    """

    def __init__(self, name: str = "Test-01", address: str = "00:11:22:33:44:55") -> None:
        """Create a device that accepts everything and says nothing."""
        self.name = name
        self.address = address
        self.writes: list[tuple[str, bytes, bool]] = []
        self.subscribed: dict[str, Callable[[Any, bytearray], None]] = {}
        self.connected = False
        self.on_write: Callable[[str, bytes], None] = lambda characteristic, data: None
        self.failures: dict[str, Exception | None] = {}
        self._loop: asyncio.AbstractEventLoop | None = None
        self._on_disconnect: Callable[[], None] = lambda: None

    def notify(self, characteristic: str, data: bytes) -> None:
        """Send a notification, which is lost if nobody has subscribed to it. Works from any thread."""
        callback = self.subscribed.get(characteristic.lower())
        if callback is not None and self._loop is not None:
            sender = types.SimpleNamespace(uuid=characteristic.lower())
            self._loop.call_soon_threadsafe(callback, sender, bytearray(data))

    def drop(self) -> None:
        """Break the connection, as when the battery is empty."""
        self.connected = False
        self.subscribed.clear()
        assert self._loop is not None
        self._loop.call_soon_threadsafe(self._on_disconnect)


def install(monkeypatch: pytest.MonkeyPatch, *peripherals: FakePeripheral) -> None:
    """Replace ``bleak`` by a version that finds exactly these devices."""

    class BleakScanner:
        """Finds the simulated devices at once."""

        @staticmethod
        async def find_device_by_address(address: str, timeout: float = 10.0) -> FakePeripheral | None:
            """Return the device with this address, or ``None``."""
            return next((p for p in peripherals if p.address.lower() == address.lower()), None)

        @staticmethod
        async def find_device_by_filter(
            wanted: Callable[[Any, Any], bool], timeout: float = 10.0
        ) -> FakePeripheral | None:
            """Return the first device that ``wanted`` accepts, or ``None``."""
            return next((p for p in peripherals if wanted(p, types.SimpleNamespace(local_name=p.name))), None)

    class BleakClient:
        """Connection to one simulated device."""

        def __init__(
            self, device: FakePeripheral, disconnected_callback: Callable[[Any], None], timeout: float = 30.0
        ) -> None:
            """Store the device; nothing happens until :meth:`connect`."""
            self._device = device
            self._on_disconnect = disconnected_callback

        async def _call(self, name: str, needs_connection: bool = True) -> None:
            """Raise the failure scripted for a method, or hang."""
            if name in self._device.failures:
                failure = self._device.failures[name]
                if failure is not None:
                    raise failure
                try:
                    await asyncio.sleep(3600)
                finally:
                    await asyncio.sleep(0.05)  # real Bluetooth stacks need a moment to abort, too
            if needs_connection and not self._device.connected:
                raise BleakError("Not connected")

        async def connect(self) -> None:
            """Connect to the device."""
            await self._call("connect", needs_connection=False)
            self._device._loop = asyncio.get_running_loop()
            self._device._on_disconnect = lambda: self._on_disconnect(self)
            self._device.connected = True

        async def disconnect(self) -> None:
            """Disconnect, which also ends all subscriptions."""
            await self._call("disconnect", needs_connection=False)
            self._device.connected = False
            self._device.subscribed.clear()
            self._on_disconnect(self)

        async def start_notify(self, characteristic: str, callback: Callable[[Any, bytearray], None]) -> None:
            """Subscribe to a characteristic."""
            await self._call("start_notify")
            self._device.subscribed[characteristic.lower()] = callback

        async def write_gatt_char(self, characteristic: str, data: bytes, response: bool = False) -> None:
            """Write to a characteristic."""
            await self._call("write_gatt_char")
            self._device.writes.append((characteristic.lower(), bytes(data), response))
            self._device.on_write(characteristic.lower(), bytes(data))

    package: Any = types.ModuleType("bleak")
    package.BleakScanner, package.BleakClient = BleakScanner, BleakClient
    package.exc = types.ModuleType("bleak.exc")
    package.exc.BleakError = BleakError
    monkeypatch.setitem(sys.modules, "bleak", package)
    monkeypatch.setitem(sys.modules, "bleak.exc", package.exc)
