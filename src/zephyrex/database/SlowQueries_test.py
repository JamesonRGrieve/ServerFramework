# SPDX-License-Identifier: AGPL-3.0-or-later
"""Slow statements and waits for a connection are reported when an app turns
it on, without the values that were bound (SFO #144)."""

import asyncio
import threading
import time
from pathlib import Path
from typing import Any, Iterator, List

import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import create_async_engine

from zephyrex.database import PoolMonitor
from zephyrex.database import SlowQueries as module
from zephyrex.database.SlowQueries import (
    MAX_REMEMBERED,
    REPEAT_SECONDS,
    SETTING,
    SlowQueries,
    TimedAsyncQueuePool,
    TimedQueuePool,
    slow_query_seconds,
    time_checkouts,
)
from zephyrex.lib.Metrics import (
    InMemoryMetricsBackend,
    get_metrics_backend,
    set_metrics_backend,
)

SLOW = 0.05
LABEL = frozenset({("pool", "primary")})


@pytest.fixture
def metrics() -> Iterator[InMemoryMetricsBackend]:
    before = get_metrics_backend()
    backend = InMemoryMetricsBackend()
    set_metrics_backend(backend)
    try:
        yield backend
    finally:
        set_metrics_backend(before)


@pytest.fixture
def warnings(monkeypatch: pytest.MonkeyPatch) -> List[str]:
    seen: List[str] = []
    monkeypatch.setattr(module.logger, "warning", seen.append)
    return seen


def _with_sleep(engine: Engine) -> Engine:
    """``engine`` with a ``nap(seconds, value)`` function in SQL."""

    @event.listens_for(engine, "connect")
    def _add(connection: Any, record: Any) -> None:
        def nap(seconds: float, value: str) -> str:
            time.sleep(seconds)
            return value

        connection.create_function("nap", 2, nap)

    return engine


@pytest.fixture
def engine(tmp_path: Path) -> Iterator[Engine]:
    made = _with_sleep(
        create_engine(
            f"sqlite:///{tmp_path / 'slow.db'}",
            poolclass=TimedQueuePool,
            pool_size=1,
            max_overflow=0,
            connect_args={"check_same_thread": False},
        )
    )
    try:
        yield made
    finally:
        made.dispose()


def _nap(engine: Engine, seconds: float, value: str = "x") -> None:
    with engine.connect() as connection:
        connection.execute(
            text("SELECT nap(:seconds, :value)"), {"seconds": seconds, "value": value}
        )


def _slow(metrics: InMemoryMetricsBackend) -> float:
    return metrics.counters.get(("database_slow_queries_total", LABEL), 0)


def test_a_slow_statement_is_logged_without_its_values(
    engine: Engine,
    metrics: InMemoryMetricsBackend,
    warnings: List[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # This file is in zephyrex/database, whose frames are passed over.
    monkeypatch.setattr(
        PoolMonitor, "_PLUMBING", ("/sqlalchemy/", "/PoolMonitor.py", "/SlowQueries.py")
    )
    SlowQueries(slow_after=SLOW).watch("primary", engine)
    _nap(engine, 0, "quick-secret")
    assert not warnings and _slow(metrics) == 0
    _nap(engine, SLOW * 2, "slow-secret")
    [line] = warnings
    assert "SELECT nap(" in line and "primary" in line
    assert "SlowQueries_test.py:" in line
    assert "secret" not in line
    assert _slow(metrics) == 1
    assert len(metrics.histograms[("database_query_seconds", LABEL)]) == 2


def test_a_copy_of_the_engine_is_timed_too(
    engine: Engine, metrics: InMemoryMetricsBackend, warnings: List[str]
) -> None:
    """Sessions run on such a copy (``LazyBegin``)."""
    SlowQueries(slow_after=SLOW).watch("primary", engine)
    _nap(engine.execution_options(anything=True), SLOW * 2)
    assert _slow(metrics) == 1 and len(warnings) == 1


def test_the_same_statement_is_logged_once_a_minute(
    engine: Engine,
    metrics: InMemoryMetricsBackend,
    warnings: List[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    watching = SlowQueries(slow_after=SLOW)
    watching.watch("primary", engine)
    for _ in range(3):
        _nap(engine, SLOW * 2)
    assert len(warnings) == 1 and _slow(metrics) == 3
    later = time.monotonic() + REPEAT_SECONDS
    monkeypatch.setattr(module.time, "monotonic", lambda: later)
    watching._log("primary", "SELECT nap(?, ?)", 1.0)
    assert "2 more" in warnings[-1]


def test_what_it_remembers_is_bounded(warnings: List[str]) -> None:
    watching = SlowQueries(slow_after=SLOW)
    for number in range(MAX_REMEMBERED + 5):
        watching._log("primary", f"SELECT {number}", 1.0)
    assert len(watching._logged) <= MAX_REMEMBERED


def test_a_slow_statement_that_fails_counts(
    metrics: InMemoryMetricsBackend, warnings: List[str], tmp_path: Path
) -> None:
    engine = create_engine(f"sqlite:///{tmp_path / 'fails.db'}")

    @event.listens_for(engine, "connect")
    def _add(connection: Any, record: Any) -> None:
        def fail() -> None:
            time.sleep(SLOW * 2)
            raise ValueError("no")

        connection.create_function("fail", 0, fail)

    SlowQueries(slow_after=SLOW).watch("primary", engine)
    try:
        with pytest.raises(OperationalError):
            with engine.connect() as connection:
                connection.execute(text("SELECT fail()"))
    finally:
        engine.dispose()
    assert _slow(metrics) == 1 and "SELECT fail()" in warnings[0]


def test_a_wait_for_a_connection_is_measured(
    engine: Engine, metrics: InMemoryMetricsBackend, warnings: List[str]
) -> None:
    SlowQueries(slow_after=SLOW).watch("primary", engine)
    held = engine.connect()
    waiting = threading.Thread(target=_nap, args=(engine, 0))
    waiting.start()
    time.sleep(SLOW * 3)
    held.close()
    waiting.join()
    waits = metrics.histograms[("database_connection_wait_seconds", LABEL)]
    assert len(waits) == 2 and max(waits) >= SLOW
    assert metrics.counters[("database_slow_connection_waits_total", LABEL)] == 1


def test_an_async_engine(
    metrics: InMemoryMetricsBackend, warnings: List[str], tmp_path: Path
) -> None:
    async def ask() -> None:
        engine = create_async_engine(
            f"sqlite+aiosqlite:///{tmp_path / 'async.db'}",
            poolclass=TimedAsyncQueuePool,
        )
        SlowQueries(slow_after=1e-9).watch("primary", engine)
        async with engine.connect() as connection:
            await connection.execute(text("SELECT 1"))
        await engine.dispose()

    asyncio.run(ask())
    assert _slow(metrics) >= 1
    assert metrics.histograms[("database_connection_wait_seconds", LABEL)]


def test_off_nothing_is_watched(
    engine: Engine, metrics: InMemoryMetricsBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(module, "env", lambda name: "")
    SlowQueries().watch("primary", engine)
    _nap(engine, SLOW)
    assert not metrics.histograms
    sync_config: dict[str, Any] = {}
    async_config: dict[str, Any] = {}
    time_checkouts(sync_config, async_config)
    assert not sync_config and not async_config


def test_on_the_pools_are_timed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(module, "env", lambda name: "0.5")
    sync_config: dict[str, Any] = {}
    async_config: dict[str, Any] = {"poolclass": "its own"}
    time_checkouts(sync_config, async_config)
    assert sync_config == {"poolclass": TimedQueuePool}
    assert async_config == {"poolclass": "its own"}


@pytest.mark.parametrize("raw", ["-1", "soon", "inf", "nan"])
def test_a_wrong_setting_is_refused(raw: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(module, "env", lambda name: raw)
    with pytest.raises(ValueError, match=SETTING):
        slow_query_seconds()
