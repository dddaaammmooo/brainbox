"""An asyncio event loop in a background thread, for blocking code that needs asynchronous libraries."""

from __future__ import annotations

import asyncio
import concurrent.futures
import threading
from collections.abc import Coroutine
from typing import Any, TypeVar

T = TypeVar("T")  # result of an operation


class BackgroundLoop:
    """Runs asynchronous operations one after another or side by side, all in the same thread."""

    #: Time in seconds that cancelled tasks get to clean up.
    _GRACE_S: float = 1.0

    def __init__(self, name: str) -> None:
        """Start the thread.

        Args:
            name: Name of the thread, for debugging.
        """
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, name=name, daemon=True)
        self._thread.start()

    def run(self, operation: Coroutine[Any, Any, T], timeout_s: float) -> T:
        """Run an operation and wait for its result.

        Args:
            operation: Coroutine to run.
            timeout_s: Longest time to wait, in seconds.

        Returns:
            What the coroutine returns.

        Raises:
            TimeoutError: If it takes longer, or runs into a timeout itself. The operation is cancelled.
            Exception: Whatever else the coroutine raises.
        """
        future = asyncio.run_coroutine_threadsafe(operation, self._loop)
        try:
            return future.result(timeout_s)
        except (concurrent.futures.TimeoutError, asyncio.TimeoutError, TimeoutError) as exc:
            future.cancel()
            raise TimeoutError(str(exc)) from exc

    def stop(self) -> None:
        """Cancel what is still running, and end the thread. Nothing can be run afterwards."""
        asyncio.run_coroutine_threadsafe(self._abandon_tasks(), self._loop)
        self._thread.join()
        self._loop.close()

    async def _abandon_tasks(self) -> None:
        """Cancel all tasks, give them a moment to clean up, and stop the event loop."""
        unfinished = asyncio.all_tasks() - {asyncio.current_task()}
        for task in unfinished:
            task.cancel()
        if unfinished:
            await asyncio.wait(unfinished, timeout=self._GRACE_S)
        self._loop.stop()
