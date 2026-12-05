# SPDX-License-Identifier: AGPL-3.0-or-later
"""A pooled connection is pinged on checkout only after sitting idle
``DATABASE_POOL_PING_IDLE_SECONDS``; a dead one found that way is replaced,
and one reused unpinged that turns out dead is reported."""

from pathlib import Path
from typing import Any, Iterator, List

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import DBAPIError
from sqlalchemy.pool import QueuePool

from zephyrex.database import PoolPing
from zephyrex.database.PoolPing import (
    PING_IDLE_SECONDS_DEFAULT,
    apply_ping_policy,
    ping_idle_connections,
    ping_idle_seconds,
)

IDLE = 30.0


class _Clock:
    """``time.monotonic`` for the module, moved by hand."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    fake = _Clock()
    monkeypatch.setattr(PoolPing.time, "monotonic", fake)
    return fake


@pytest.fixture
def engine(tmp_path: Path) -> Iterator[Engine]:
    made = create_engine(
        f"sqlite:///{tmp_path / 'ping.db'}",
        poolclass=QueuePool,
        pool_size=1,
        max_overflow=0,
    )
    ping_idle_connections(made, IDLE)
    try:
        yield made
    finally:
        made.dispose()


@pytest.fixture
def pings(engine: Engine, monkeypatch: pytest.MonkeyPatch) -> List[Any]:
    """Every ping the dialect is asked for."""
    seen: List[Any] = []
    real = engine.dialect.do_ping

    def counted(dbapi_connection: Any) -> bool:
        seen.append(dbapi_connection)
        return real(dbapi_connection)

    monkeypatch.setattr(engine.dialect, "do_ping", counted)
    return seen


def _select_one(engine: Engine) -> Any:
    with engine.connect() as connection:
        return connection.execute(text("SELECT 1")).scalar()


def test_a_connection_reused_soon_is_not_pinged(
    engine: Engine, pings: List[Any], clock: _Clock
) -> None:
    _select_one(engine)
    clock.now += IDLE - 1
    _select_one(engine)
    assert pings == []


def test_a_connection_idle_past_the_window_is_pinged(
    engine: Engine, pings: List[Any], clock: _Clock
) -> None:
    _select_one(engine)
    clock.now += IDLE
    assert _select_one(engine) == 1
    assert len(pings) == 1


def test_a_dead_idle_connection_is_replaced_before_use(
    engine: Engine, clock: _Clock
) -> None:
    with engine.connect() as connection:
        first = connection.connection.dbapi_connection
        assert first is not None
    clock.now += IDLE
    # The server dropped it while it sat in the pool.
    first.close()
    with engine.connect() as connection:
        assert connection.execute(text("SELECT 1")).scalar() == 1
        assert connection.connection.dbapi_connection is not first


def test_a_dead_connection_reused_unpinged_is_reported(
    engine: Engine, clock: _Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    warnings: List[str] = []
    monkeypatch.setattr(
        PoolPing.logger,
        "warning",
        lambda message, *args: warnings.append(message % args),
    )
    with engine.connect() as connection:
        first = connection.connection.dbapi_connection
        assert first is not None
    first.close()  # dropped within the idle window
    with pytest.raises(DBAPIError):
        _select_one(engine)
    assert len(warnings) == 1
    assert "DATABASE_POOL_PING_IDLE_SECONDS" in warnings[0]
    # The dead connection was discarded: the next checkout works.
    assert _select_one(engine) == 1


def test_zero_pings_every_checkout_through_pool_pre_ping() -> None:
    config: dict = {}
    apply_ping_policy(config, 0)
    assert config["pool_pre_ping"] is True
    apply_ping_policy(config, IDLE)
    assert config["pool_pre_ping"] is False


@pytest.mark.parametrize(
    "raw, seconds",
    [
        ("", PING_IDLE_SECONDS_DEFAULT),
        ("0", 0.0),
        ("5", 5.0),
        ("2.5", 2.5),
        ("-1", PING_IDLE_SECONDS_DEFAULT),
    ],
)
def test_the_setting(monkeypatch: pytest.MonkeyPatch, raw: str, seconds: float) -> None:
    monkeypatch.setenv("DATABASE_POOL_PING_IDLE_SECONDS", raw)
    assert ping_idle_seconds() == seconds
