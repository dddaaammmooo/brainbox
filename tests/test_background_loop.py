"""Tests for :class:`acquisition._background.BackgroundLoop`."""

from __future__ import annotations

import asyncio
import gc
import threading

import pytest

from acquisition._background import BackgroundLoop


async def number_of_thread() -> int:
    """Return the identifier of the thread in which this runs."""
    await asyncio.sleep(0)
    return threading.get_ident()


async def fail(error: Exception) -> None:
    """Raise an exception."""
    raise error


def test_operations_run_in_one_other_thread() -> None:
    """The caller waits for the result; all operations share a thread, whoever calls."""
    loop = BackgroundLoop("Test")
    first, second = (loop.run(number_of_thread(), timeout_s=5.0) for _ in range(2))
    loop.stop()
    assert first == second != threading.get_ident()


def test_errors_reach_the_caller() -> None:
    """An exception ends the operation, not the loop."""
    loop = BackgroundLoop("Test")
    with pytest.raises(OSError, match="radio is off"):
        loop.run(fail(OSError("radio is off")), timeout_s=5.0)
    assert loop.run(number_of_thread(), timeout_s=5.0)
    loop.stop()


def test_operation_that_takes_too_long_is_cancelled() -> None:
    """The caller gets the built-in TimeoutError in every version of Python."""
    cancelled = threading.Event()

    async def hang() -> None:
        """Wait for an hour, unless cancelled."""
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    loop = BackgroundLoop("Test")
    with pytest.raises(TimeoutError):
        loop.run(hang(), timeout_s=0.05)
    assert cancelled.wait(5.0)
    loop.stop()


def test_timeouts_of_the_operation_itself_look_the_same() -> None:
    """Before Python 3.11, asyncio had an exception of its own for them."""
    loop = BackgroundLoop("Test")
    with pytest.raises(TimeoutError):
        loop.run(asyncio.wait_for(asyncio.sleep(3600), 0.01), timeout_s=5.0)
    loop.stop()


def test_stop_cleans_up_what_is_still_running() -> None:
    """Tasks can end in an orderly way, but not hold up the caller; the thread ends."""
    threads = threading.active_count()
    ended: list[str] = []

    async def work(name: str, last_words_s: float) -> None:
        """Run until cancelled, and then need some more time."""
        try:
            await asyncio.sleep(3600)
        finally:
            await asyncio.sleep(last_words_s)
            ended.append(name)

    async def begin() -> list[asyncio.Task[None]]:
        """Start two tasks and return them, so that they are not collected as garbage."""
        tasks = [asyncio.ensure_future(work(*args)) for args in (("quick", 0.05), ("stubborn", 3600.0))]
        await asyncio.sleep(0)
        return tasks

    loop = BackgroundLoop("Test")
    tasks = loop.run(begin(), timeout_s=5.0)
    assert threading.active_count() == threads + 1
    loop.stop()
    assert threading.active_count() == threads
    assert ended == ["quick"]
    assert len(tasks) == 2
    del tasks
    gc.collect()  # asyncio complains about the stubborn one now, not during the next test


def test_nothing_is_logged_when_all_tasks_end(caplog: pytest.LogCaptureFixture) -> None:
    """asyncio complains about tasks that are destroyed before their end; there are none."""

    async def begin() -> None:
        """Leave a task behind."""
        asyncio.ensure_future(asyncio.sleep(3600))  # noqa: RUF006
        await asyncio.sleep(0)

    loop = BackgroundLoop("Test")
    loop.run(begin(), timeout_s=5.0)
    loop.stop()
    gc.collect()
    assert caplog.messages == []
