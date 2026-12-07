# SPDX-License-Identifier: AGPL-3.0-or-later
"""Fire-and-forget work is tracked per owner: a drain waits for it within a
bound, cancels the rest, counts what it could not stop, and closes the owner
to new work; a disposed database is never reopened by a late job."""

from __future__ import annotations

import asyncio
import inspect
import os
import threading
import time
import uuid

import pytest
from sqlalchemy import text

from zephyrex.logic import BackgroundWork
from zephyrex.logic.BackgroundWork import drain, fire_and_forget, in_flight, reopen


class _Owner:
    """Stands in for a DatabaseManager: any weak-referenceable object."""


@pytest.mark.unit
def test_work_that_finishes_in_time_is_counted_completed():
    owner = _Owner()
    done = threading.Event()

    async def work() -> None:
        await asyncio.sleep(0.05)
        done.set()

    assert fire_and_forget(work(), owner=owner)
    result = drain(owner, timeout=5)
    assert done.is_set()
    assert (result.completed, result.cancelled, result.abandoned) == (1, 0, 0)
    assert in_flight(owner) == 0


@pytest.mark.unit
def test_work_still_awaiting_at_the_deadline_is_cancelled_and_counted():
    owner = _Owner()
    started = threading.Event()
    finished = threading.Event()

    async def work() -> None:
        started.set()
        await asyncio.sleep(30)
        finished.set()

    fire_and_forget(work(), owner=owner)
    assert started.wait(5)
    began = time.monotonic()
    result = drain(owner, timeout=0.1)
    assert time.monotonic() - began < 5
    assert (result.completed, result.cancelled, result.abandoned) == (0, 1, 0)
    assert not finished.is_set()
    assert in_flight(owner) == 0


@pytest.mark.unit
def test_work_blocked_in_sync_code_is_counted_abandoned(monkeypatch):
    owner = _Owner()
    started = threading.Event()
    release = threading.Event()
    monkeypatch.setattr(BackgroundWork, "CANCEL_GRACE_SECONDS", 0.1)

    async def work() -> None:
        started.set()
        release.wait(10)  # sync: a cancel cannot land until it returns

    fire_and_forget(work(), owner=owner)
    assert started.wait(5)
    try:
        result = drain(owner, timeout=0.05)
        assert (result.completed, result.cancelled, result.abandoned) == (0, 0, 1)
    finally:
        release.set()


@pytest.mark.unit
def test_a_closed_owner_refuses_new_work_without_running_it():
    owner = _Owner()
    drain(owner, timeout=0)
    ran = threading.Event()

    async def work() -> None:
        ran.set()

    coro = work()
    assert fire_and_forget(coro, owner=owner) is False
    assert inspect.getcoroutinestate(coro) == inspect.CORO_CLOSED  # no warning
    assert not ran.wait(0.2)
    assert drain(owner, timeout=0).refused == 1

    reopen(owner)
    assert fire_and_forget(work(), owner=owner)
    assert ran.wait(5)


@pytest.mark.unit
def test_closing_one_owner_leaves_another_open():
    closed, other = _Owner(), _Owner()
    drain(closed, timeout=0)
    ran = threading.Event()

    async def work() -> None:
        ran.set()

    assert fire_and_forget(work(), owner=other)
    assert ran.wait(5)
    drain(other, timeout=5)


def _open_fds_to(path: str) -> int:
    count = 0
    for fd in os.listdir("/proc/self/fd"):
        try:
            if os.readlink(f"/proc/self/fd/{fd}") == path:
                count += 1
        except OSError:
            continue
    return count


@pytest.mark.skipif(not os.path.isdir("/proc/self/fd"), reason="needs /proc")
def test_a_hook_fired_just_before_dispose_leaves_no_open_database_file():
    """The leak this closes: a late job connected after ``dispose_all`` and
    held the new pool's connection (an open SQLite file) for good."""
    from zephyrex.database.DatabaseManager import DatabaseManager

    manager = DatabaseManager(
        db_prefix=f"test.bgwork.{uuid.uuid4().hex[:8]}", test_connection=False
    )
    manager.init_engine_config()
    manager.init_worker()
    path = os.path.realpath(str(manager.engine.url.database))
    connected = threading.Event()
    try:

        async def late_hook() -> None:
            await asyncio.sleep(0.2)
            with manager.engine.connect() as connection:
                connection.execute(text("SELECT 1"))
            connected.set()

        assert fire_and_forget(late_hook(), owner=manager)
        manager.dispose_all()
        assert connected.is_set(), "dispose_all did not wait for the hook"
        assert _open_fds_to(path) == 0
        assert fire_and_forget(late_hook(), owner=manager) is False
    finally:
        manager.dispose_all()
        for suffix in ("", "-wal", "-shm"):
            if os.path.exists(path + suffix):
                os.remove(path + suffix)


@pytest.mark.unit
@pytest.mark.parametrize(
    "raw, expected",
    [("0.5", 0.5), ("0", 0.0), ("", 10.0), ("soon", 10.0), ("-3", 10.0), ("nan", 10.0)],
)
def test_the_drain_timeout_comes_from_its_declared_variable(monkeypatch, raw, expected):
    from zephyrex.lib import Environment

    monkeypatch.setattr(Environment.settings, "BACKGROUND_DRAIN_SECONDS", raw)
    assert BackgroundWork.drain_timeout() == expected


@pytest.mark.unit
def test_a_cache_call_that_times_out_leaves_work_a_drain_reports():
    """``_cache_sync_run`` called from a running loop waits only up to its
    timeout; the worker it leaves running is unowned work, not a lost thread."""
    from zephyrex.logic.AbstractLogicManager.manager import _cache_sync_run

    release = threading.Event()

    async def slow_cache_call() -> str:
        while not release.is_set():
            await asyncio.sleep(0.01)
        return "late"

    async def caller() -> None:
        with pytest.raises(TimeoutError):
            _cache_sync_run(slow_cache_call(), timeout=0.05)

    asyncio.run(caller())
    try:
        assert in_flight(None) >= 1  # the timed-out worker is still tracked
        result = drain(None, timeout=0.05, close=False)
        assert result.cancelled + result.abandoned >= 1
    finally:
        release.set()


@pytest.mark.unit
def test_a_bridged_cache_call_still_returns_its_result():
    from zephyrex.logic.AbstractLogicManager.manager import (
        _cache_sync_run,
        bridged_from_loop,
    )

    async def cache_call() -> object:
        return bridged_from_loop()

    async def caller() -> None:
        assert _cache_sync_run(cache_call(), timeout=5) is asyncio.get_running_loop()

    asyncio.run(caller())
