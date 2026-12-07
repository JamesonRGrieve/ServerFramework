# SPDX-License-Identifier: AGPL-3.0-or-later
"""``dispose_all`` releases every pool a DatabaseManager built: the sync,
async and setup engines', and each read replica's.

It used to leave the async engine's pool alone (it called an
``AsyncEngine.sync_dispose`` that does not exist and swallowed the
AttributeError) and never touched the replicas, so a disposed app kept
those connections and their SQLite files open until the process exited:
the worker kept growing across a full run (sf-data-05)."""

import asyncio
from pathlib import Path
from typing import Any, Iterator

import pytest
from sqlalchemy import text

from zephyrex.database.DatabaseManager import DatabaseManager


@pytest.fixture
def manager(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[Any]:
    monkeypatch.setenv("DATABASE_TYPE", "sqlite")
    monkeypatch.setenv("DATABASE_NAME", str(tmp_path / "primary.db"))
    monkeypatch.setenv("DB_REPLICA_URLS", f"sqlite:///{tmp_path / 'replica.db'}")
    made = DatabaseManager(db_prefix="", test_connection=False)
    made.init_worker()
    yield made
    made.dispose_all()


def _use_async(async_engine: Any) -> None:
    """Check a connection out of ``async_engine`` and back in."""

    async def select_one() -> None:
        async with async_engine.connect() as connection:
            await connection.execute(text("SELECT 1"))

    asyncio.run(select_one())


def _use_sync(engine: Any) -> None:
    with engine.connect() as connection:
        connection.execute(text("SELECT 1"))


def test_the_async_pool_is_disposed(manager: Any) -> None:
    _use_async(manager.async_engine)
    pool = manager.async_engine.sync_engine.pool
    assert pool.checkedin() == 1
    manager.dispose_all()
    assert manager.async_engine.sync_engine.pool is not pool
    assert pool.checkedin() == 0


def test_the_replica_pools_are_disposed(manager: Any) -> None:
    (engine,) = manager._replica_engines.values()
    (async_engine,) = manager._replica_async_engines.values()
    _use_sync(engine)
    _use_async(async_engine)
    pool, async_pool = engine.pool, async_engine.sync_engine.pool
    assert pool.checkedin() == 1 and async_pool.checkedin() == 1
    manager.dispose_all()
    assert engine.pool is not pool and pool.checkedin() == 0
    assert async_engine.sync_engine.pool is not async_pool
    assert async_pool.checkedin() == 0


def test_the_sync_pools_are_disposed_as_before(manager: Any) -> None:
    _use_sync(manager.engine)
    pool = manager.engine.pool
    manager.dispose_all()
    assert manager.engine.pool is not pool and pool.checkedin() == 0


def test_inside_a_running_loop_the_async_pool_is_closed(manager: Any) -> None:
    """Called from inside a running loop, ``dispose_all`` still closes the
    async pool's connections (on a loop of its own). It used to only drop
    the pool, and each aiosqlite connection's thread kept its file open."""
    _use_async(manager.async_engine)
    pool = manager.async_engine.sync_engine.pool
    assert pool.checkedin() == 1

    async def dispose_inside_the_loop() -> None:
        manager.dispose_all()

    asyncio.run(dispose_inside_the_loop())
    assert manager.async_engine.sync_engine.pool is not pool
    assert pool.checkedin() == 0


def test_a_disposed_manager_still_serves(manager: Any) -> None:
    """Disposing releases connections, not the engines: an app used after
    its test's dispose (a session-scoped fixture's) reconnects."""
    manager.dispose_all()
    _use_sync(manager.engine)
    _use_async(manager.async_engine)
