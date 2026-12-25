# SPDX-License-Identifier: AGPL-3.0-or-later
"""Pools keep their busiest connections warm (zephyrex.database.PoolReuse).

The settings tests run everywhere. The PostgreSQL tests need the
PostgresTestDatabases plugin (``ZEPHYREX_TEST_DATABASE=postgresql``): a LIFO
pool keeps answering from the connection last returned, where FIFO rotated
through every open one, and a prepare threshold of 0 prepares a statement
on its first run.
"""

import os
from typing import Any, Dict, Iterator, List
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine

from zephyrex.database import PostgresTestDatabases
from zephyrex.database.PoolReuse import apply_reuse_policy, prepare_threshold
from zephyrex.lib import Environment


def _configs() -> List[Dict[str, Any]]:
    return [{"url": "sync"}, {"url": "async"}]


def test_sqlite_pools_are_left_alone():
    sync, async_ = _configs()
    apply_reuse_policy((sync, async_), "sqlite", sync_config=sync)
    assert sync == {"url": "sync"} and async_ == {"url": "async"}


def test_server_pools_hand_out_the_last_returned_connection_by_default():
    sync, async_ = _configs()
    apply_reuse_policy((sync, async_), "postgresql", sync_config=sync)
    assert sync["pool_use_lifo"] is True and async_["pool_use_lifo"] is True
    # psycopg's own threshold stays unless one is configured.
    assert "connect_args" not in sync


def test_the_setting_restores_fifo(monkeypatch):
    monkeypatch.setattr(Environment.settings, "DATABASE_POOL_LIFO", "false")
    sync, async_ = _configs()
    apply_reuse_policy((sync, async_), "mysql", sync_config=sync)
    assert sync["pool_use_lifo"] is False and async_["pool_use_lifo"] is False


@pytest.mark.parametrize("raw, expected", [("0", 0), ("2", 2), ("none", None)])
def test_a_prepare_threshold_reaches_the_psycopg_engine_only(
    monkeypatch, raw, expected
):
    monkeypatch.setattr(Environment.settings, "DATABASE_PREPARE_THRESHOLD", raw)
    sync, async_ = _configs()
    sync["connect_args"] = {"kept": 1}
    apply_reuse_policy((sync, async_), "postgresql", sync_config=sync)
    assert sync["connect_args"] == {"kept": 1, "prepare_threshold": expected}
    assert "connect_args" not in async_  # asyncpg has its own cache


def test_a_negative_threshold_is_refused(monkeypatch):
    monkeypatch.setattr(Environment.settings, "DATABASE_PREPARE_THRESHOLD", "-1")
    with pytest.raises(ValueError):
        prepare_threshold()


def test_the_manager_builds_its_server_pools_with_the_policy(monkeypatch):
    from zephyrex.database.DatabaseManager import DatabaseManager

    # Settings are read from Environment.settings, as the other tests set them.
    monkeypatch.setattr(Environment.settings, "DATABASE_PREPARE_THRESHOLD", "1")

    env = {
        "DATABASE_TYPE": "postgresql",
        "DATABASE_NAME": "app",
        "DATABASE_USER": "user",
        "DATABASE_PASSWORD": "pass",
        "DATABASE_HOST": "db.example",
        "DATABASE_PORT": "5432",
        "DATABASE_SSL": "disable",
        "DATABASE_MAX_CONNECTIONS": "100",
    }
    with patch.dict(os.environ, env, clear=True):
        manager = DatabaseManager("test.reuse")
    assert manager.engine_config["pool_use_lifo"] is True
    assert manager.async_engine_config["pool_use_lifo"] is True
    assert manager.engine_config["connect_args"] == {"prepare_threshold": 1}
    assert "connect_args" not in manager.async_engine_config


def _server_url() -> str:
    if not PostgresTestDatabases.enabled():
        pytest.skip("needs PostgreSQL (the PostgresTestDatabases plugin)")
    name = PostgresTestDatabases.server_name("poolreuse")
    PostgresTestDatabases.ensure_database(name)
    host = os.environ.get("ZEPHYREX_TEST_PG_HOST", "localhost")
    port = os.environ.get("ZEPHYREX_TEST_PG_PORT", "5432")
    user = os.environ.get("ZEPHYREX_TEST_PG_USER", "sf_test")
    return f"postgresql+psycopg://{user}@{host}:{port}/{name}"


def _backends_used(engine: Engine, checkouts: int) -> List[int]:
    """Open three connections at once (a burst), return them, then check
    out ``checkouts`` times one after another: the backend pid of each."""
    burst = [engine.connect() for _ in range(3)]
    for connection in burst:
        connection.execute(text("SELECT 1"))
    for connection in burst:
        connection.close()
    pids: List[int] = []
    for _ in range(checkouts):
        with engine.connect() as connection:
            pids.append(
                int(connection.execute(text("SELECT pg_backend_pid()")).scalar_one())
            )
    return pids


@pytest.fixture
def engines() -> Iterator[Dict[str, Engine]]:
    url = _server_url()
    made = {
        "lifo": create_engine(url, pool_size=3, max_overflow=0, pool_use_lifo=True),
        "fifo": create_engine(url, pool_size=3, max_overflow=0),
    }
    yield made
    for engine in made.values():
        engine.dispose()


def test_lifo_keeps_one_connection_busy_where_fifo_rotates(engines):
    assert len(set(_backends_used(engines["lifo"], 6))) == 1
    assert len(set(_backends_used(engines["fifo"], 6))) == 3


def test_a_threshold_of_zero_prepares_on_the_first_run():
    url = _server_url()
    engine = create_engine(
        url, pool_size=1, max_overflow=0, connect_args={"prepare_threshold": 0}
    )
    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1 AS once")).scalar()
            prepared = connection.exec_driver_sql(
                "SELECT count(*) FROM pg_prepared_statements"
            ).scalar()
        assert prepared >= 1
    finally:
        engine.dispose()
