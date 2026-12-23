# SPDX-License-Identifier: AGPL-3.0-or-later
"""Tests for ``lib.AdvisoryLock``."""

from __future__ import annotations

import asyncio

import pytest

from zephyrex.lib.AdvisoryLock import (
    InMemoryAdvisoryLock,
    LockTimeoutError,
    acquire_lock,
)


@pytest.fixture(autouse=True)
def _reset_locks():
    InMemoryAdvisoryLock._locks.clear()
    yield
    InMemoryAdvisoryLock._locks.clear()


@pytest.mark.unit
async def test_acquire_lock_serializes_critical_section():
    order: list[str] = []

    async def worker(name: str, sleep: float):
        async with acquire_lock("test.section"):
            order.append(f"start:{name}")
            await asyncio.sleep(sleep)
            order.append(f"end:{name}")

    await asyncio.gather(worker("a", 0.05), worker("b", 0.01))
    # The two critical sections must not interleave.
    assert order[0].startswith("start:")
    assert order[1].startswith("end:")
    assert order[2].startswith("start:")
    assert order[3].startswith("end:")


@pytest.mark.unit
async def test_acquire_lock_timeout_raises():
    async def hold():
        async with acquire_lock("test.held"):
            await asyncio.sleep(0.2)

    holder = asyncio.create_task(hold())
    await asyncio.sleep(0.01)  # ensure holder grabs first
    with pytest.raises(LockTimeoutError):
        async with acquire_lock("test.held", timeout=0.05):
            pass
    await holder


@pytest.mark.unit
async def test_distinct_names_do_not_block():
    started = asyncio.Event()
    finished = asyncio.Event()

    async def hold_a():
        async with acquire_lock("name.a"):
            started.set()
            await finished.wait()

    holder = asyncio.create_task(hold_a())
    await started.wait()
    # If 'name.b' is independent, this returns promptly.
    async with acquire_lock("name.b", timeout=0.5):
        pass
    finished.set()
    await holder


@pytest.mark.unit
async def test_lock_releases_on_exception():
    with pytest.raises(ValueError):
        async with acquire_lock("test.errpath"):
            raise ValueError("boom")
    # Should be reacquirable immediately.
    async with acquire_lock("test.errpath", timeout=0.1):
        pass


# ---------- held_across_workers ------------------------------------------


def test_held_across_workers_makes_the_next_holder_wait(tmp_path):
    import threading

    from sqlalchemy import create_engine

    from zephyrex.lib.AdvisoryLock import held_across_workers

    engine = create_engine(f"sqlite:///{tmp_path / 'server.sqlite'}")
    order: list[str] = []

    def second() -> None:
        with held_across_workers("rollup", engine):
            order.append("second")

    try:
        with held_across_workers("rollup", engine):
            waiting = threading.Thread(target=second)
            waiting.start()
            waiting.join(0.3)
            assert waiting.is_alive(), "the second holder did not wait"
            order.append("first")
        waiting.join(10)
        assert order == ["first", "second"]
        with held_across_workers("rollup", engine):
            pass  # given up by both
    finally:
        engine.dispose()


class _PgConnection:
    def __init__(self, seen: list, unlock_fails: bool) -> None:
        self.seen, self.unlock_fails = seen, unlock_fails
        self.invalidated = self.closed = False

    def execution_options(self, **options):
        self.seen.append(f"options {options}")
        return self

    def execute(self, statement, parameters=None):
        sql = str(statement)
        if "unlock" in sql and self.unlock_fails:
            raise ConnectionError("database away")
        self.seen.append(f"{sql} {parameters}")

    def invalidate(self) -> None:
        self.invalidated = True

    def close(self) -> None:
        self.closed = True


class _Postgres:
    class dialect:
        name = "postgresql"

    def __init__(self, unlock_fails: bool = False) -> None:
        self.seen: list = []
        self.connection = _PgConnection(self.seen, unlock_fails)

    def connect(self):
        return self.connection


def test_on_postgres_the_lock_is_a_session_lock_given_back():
    from zephyrex.lib.AdvisoryLock import held_across_workers

    database = _Postgres()
    with held_across_workers("rollup", database):
        assert any("pg_advisory_lock(hashtext(:name))" in s for s in database.seen)
    assert any("pg_advisory_unlock(hashtext(:name))" in s for s in database.seen)
    assert any("{'name': 'rollup'}" in s for s in database.seen)
    assert any("AUTOCOMMIT" in s for s in database.seen)
    assert database.connection.closed and not database.connection.invalidated


def test_on_postgres_a_failed_unlock_never_returns_the_lock_to_the_pool():
    from zephyrex.lib.AdvisoryLock import held_across_workers

    database = _Postgres(unlock_fails=True)
    with held_across_workers("rollup", database):
        pass
    assert database.connection.invalidated and database.connection.closed
