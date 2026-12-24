"""Shared Bluetooth Low Energy link for direct hardware adapters, on top of the optional ``bleak``."""

from __future__ import annotations

import asyncio
import concurrent.futures
import queue
import threading
import time
from collections.abc import Coroutine
from typing import Any

from .types import DeviceConnectionError, DeviceTimeoutError


class BleLink:
    """Connection to one Bluetooth Low Energy device, for use in ordinary, blocking code.

    ``bleak`` is asynchronous, so its event loop runs in a background thread while the link is open.
    Notifications wait in a queue until they are read.
    """

    #: Time in seconds that an operation may take beyond the timeouts given to ``bleak``.
    _MARGIN_S: float = 5.0

    def __init__(self, label: str) -> None:
        """Start the background thread; use :meth:`open` to get a connected link.

        Args:
            label: Human-readable device label for error messages.
        """
        self._label = label
        self._client: Any = None
        self._errors: tuple[type[Exception], ...] = (OSError,)
        # None marks the point at which the connection was lost.
        self._arrived: queue.SimpleQueue[tuple[str, bytes] | None] = queue.SimpleQueue()
        self._loop: asyncio.AbstractEventLoop | None = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, name=f"{label} Bluetooth", daemon=True)
        self._thread.start()

    @classmethod
    def open(
        cls, label: str, *, address: str = "", name_prefix: str = "", timeout_s: float = 10.0
    ) -> BleLink:
        """Look for a device and connect to it.

        Args:
            label: Human-readable device label for error messages.
            address: Bluetooth address, or the UUID that macOS uses instead.
            name_prefix: Beginning of the advertised name, used without an ``address``. The first device
                that matches is taken.
            timeout_s: Longest time to search, and again to connect, in seconds.

        Raises:
            DeviceConnectionError: If ``bleak`` is missing, Bluetooth is off, or there is no such device.
            DeviceTimeoutError: If the device does not answer.
        """
        try:
            import bleak  # type: ignore[import-not-found,unused-ignore]
            from bleak.exc import BleakError  # type: ignore[import-not-found,unused-ignore]
        except ImportError as exc:
            raise DeviceConnectionError(f"{label}: Bluetooth needs bleak (pip install bleak)") from exc
        link = cls(label)
        link._errors = (OSError, BleakError)
        try:
            link._run(link._connect(bleak, address, name_prefix, timeout_s), 2 * timeout_s)
        except BaseException:
            link._stop_loop()
            raise
        return link

    async def _connect(self, bleak: Any, address: str, name_prefix: str, timeout_s: float) -> None:
        """Find the device and connect to it; the arguments are those of :meth:`open`."""

        def is_wanted(device: Any, advertisement: Any) -> bool:
            """Compare the name in the ``advertisement``, or in the ``device`` if it is only there."""
            return (advertisement.local_name or device.name or "").startswith(name_prefix)

        if address:
            description = f"address {address}"
            device = await bleak.BleakScanner.find_device_by_address(address, timeout=timeout_s)
        else:
            description = f'a name like "{name_prefix}"'
            device = await bleak.BleakScanner.find_device_by_filter(is_wanted, timeout=timeout_s)
        if device is None:
            raise DeviceConnectionError(f"{self._label}: no Bluetooth device with {description} found")
        client = bleak.BleakClient(
            device, disconnected_callback=lambda _client: self._arrived.put(None), timeout=timeout_s
        )
        await client.connect()
        self._client = client

    def subscribe(self, characteristic: str) -> None:
        """Ask the device to send notifications of a characteristic.

        Args:
            characteristic: UUID; :meth:`read` returns it in lower case.

        Raises:
            DeviceConnectionError: If the link is closed or lost, or there is no such characteristic.
            DeviceTimeoutError: If the device does not answer.
        """
        uuid = characteristic.lower()
        self._run(
            self._open_client.start_notify(uuid, lambda _sender, data: self._arrived.put((uuid, bytes(data))))
        )

    def write(self, characteristic: str, data: bytes, *, response: bool | None = False) -> None:
        """Write to a characteristic.

        Args:
            characteristic: UUID.
            data: Bytes to write.
            response: Whether the device has to confirm that it received them. ``None`` asks for it if the
                characteristic allows that.

        Raises:
            DeviceConnectionError: If the link is closed or lost, or the device refuses.
            DeviceTimeoutError: If the device does not answer.
        """
        self._run(self._open_client.write_gatt_char(characteristic, data, response=response))

    def read(self, deadline: float) -> tuple[str, bytes]:
        """Return the next notification as ``(characteristic, data)``.

        Args:
            deadline: Latest time to return, on the clock of ``time.monotonic()``.

        Raises:
            DeviceTimeoutError: If none arrives in time.
            DeviceConnectionError: If the link is closed, or lost and everything received has been read.
        """
        _ = self._open_client
        try:
            item = self._arrived.get(timeout=max(0.0, deadline - time.monotonic()))
        except queue.Empty:
            raise DeviceTimeoutError(f"{self._label}: timed out waiting for data") from None
        if item is None:
            self._arrived.put(None)
            raise DeviceConnectionError(f"{self._label}: the device has disconnected")
        return item

    def discard_input(self) -> int:
        """Drop the notifications received so far and return their number."""
        dropped = 0
        while not self._arrived.empty():
            if self._arrived.get() is None:
                self._arrived.put(None)
                break
            dropped += 1
        return dropped

    def close(self) -> None:
        """Disconnect and end the background thread; closing twice is harmless.

        Raises:
            DeviceConnectionError: If the Bluetooth stack reports an error. The link is closed anyway.
            DeviceTimeoutError: If the device does not answer. The link is closed anyway.
        """
        client, self._client = self._client, None
        if client is not None:
            try:
                self._run(client.disconnect())
            finally:
                self._stop_loop()

    @property
    def _open_client(self) -> Any:
        """The ``BleakClient``, if the link is open."""
        if self._client is None:
            raise DeviceConnectionError(f"{self._label} is not connected")
        return self._client

    def _run(self, operation: Coroutine[Any, Any, None], timeout_s: float = 0.0) -> None:
        """Run an operation in the background thread and wait for it.

        Args:
            operation: Coroutine to run.
            timeout_s: Time in seconds that it is allowed to take, in addition to the usual margin.
        """
        assert self._loop is not None
        future = asyncio.run_coroutine_threadsafe(operation, self._loop)
        try:
            future.result(timeout_s + self._MARGIN_S)
        except (concurrent.futures.TimeoutError, asyncio.TimeoutError, TimeoutError) as exc:
            future.cancel()
            raise DeviceTimeoutError(f"{self._label}: no answer over Bluetooth") from exc
        except self._errors as exc:
            raise DeviceConnectionError(f"{self._label}: {exc}") from exc

    def _stop_loop(self) -> None:
        """End the event loop and its thread."""
        loop, self._loop = self._loop, None
        assert loop is not None
        asyncio.run_coroutine_threadsafe(self._abandon_operations(), loop)
        self._thread.join()
        loop.close()

    @staticmethod
    async def _abandon_operations() -> None:
        """Cancel what is still running, give it a second to clean up, and stop the event loop."""
        unfinished = asyncio.all_tasks() - {asyncio.current_task()}
        for task in unfinished:
            task.cancel()
        if unfinished:
            await asyncio.wait(unfinished, timeout=1.0)
        asyncio.get_running_loop().stop()
