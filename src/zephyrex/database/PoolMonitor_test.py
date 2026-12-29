# SPDX-License-Identifier: AGPL-3.0-or-later
"""The pools' gauges follow what is checked out, and a connection kept too long
is reported once, with the code that took it (SFO #133)."""

import asyncio
from pathlib import Path
from typing import Any, Iterator, List

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool, QueuePool

from zephyrex.database import PoolMonitor as module
from zephyrex.database.PoolMonitor import (
    LEAK_SECONDS_DEFAULT,
    REFRESH_SECONDS,
    PoolMonitor,
    leak_seconds,
)
from zephyrex.lib import Environment
from zephyrex.lib.Metrics import (
    InMemoryMetricsBackend,
    get_metrics_backend,
    set_metrics_backend,
)

LEAK_AFTER = 60.0
LABEL = frozenset({("pool", "primary")})


class _Clock:
    """``time.monotonic``, moved by hand."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    fake = _Clock()
    monkeypatch.setattr(module.time, "monotonic", fake)
    return fake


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


@pytest.fixture
def engine(tmp_path: Path) -> Iterator[Engine]:
    made = create_engine(
        f"sqlite:///{tmp_path / 'pool.db'}",
        poolclass=QueuePool,
        pool_size=2,
        max_overflow=1,
        pool_timeout=0.05,
    )
    try:
        yield made
    finally:
        made.dispose()


@pytest.fixture
def monitor(clock: _Clock, engine: Engine) -> PoolMonitor:
    watching = PoolMonitor(leak_after=LEAK_AFTER)
    watching.watch("primary", engine)
    return watching


def test_the_gauges_follow_the_pool(
    monitor: PoolMonitor,
    engine: Engine,
    clock: _Clock,
    metrics: InMemoryMetricsBackend,
) -> None:
    def gauge(name: str) -> float:
        monitor.refresh()
        return metrics.gauges[(name, LABEL)]

    first, second = engine.connect(), engine.connect()
    clock.now += 5
    assert gauge("database_pool_size") == 2
    assert gauge("database_pool_capacity") == 3
    assert gauge("database_pool_in_use") == 2
    assert gauge("database_pool_idle") == 0
    assert gauge("database_pool_longest_held_seconds") == 5
    first.close()
    second.close()
    assert gauge("database_pool_in_use") == 0
    assert gauge("database_pool_idle") == 2
    assert gauge("database_pool_longest_held_seconds") == 0


def test_an_exhausted_pool_shows_as_full(monitor: PoolMonitor, engine: Engine) -> None:
    held = [engine.connect() for _ in range(3)]
    with pytest.raises(PoolTimeoutError):
        engine.connect()
    (status,) = monitor.status()
    assert status.in_use == status.capacity == 3
    for connection in held:
        connection.close()
    with engine.connect() as connection:
        assert connection.execute(text("SELECT 1")).scalar() == 1


def test_a_leak_is_reported_once_with_who_took_it(
    monitor: PoolMonitor,
    engine: Engine,
    clock: _Clock,
    metrics: InMemoryMetricsBackend,
    warnings: List[str],
) -> None:
    connection = engine.connect()
    clock.now += LEAK_AFTER - 1
    monitor.refresh()
    assert warnings == []
    clock.now += 1
    monitor.refresh()
    monitor.refresh()
    assert len(warnings) == 1
    # This file sits in database/, which counts as plumbing; the caller found
    # is the test runner's.
    assert "primary" in warnings[0] and "DATABASE_POOL_LEAK_SECONDS" in warnings[0]
    assert "unknown" not in warnings[0]
    assert metrics.counters[("database_pool_leaks_total", LABEL)] == 1
    connection.close()


def test_a_returned_or_detached_connection_is_no_leak(
    monitor: PoolMonitor, engine: Engine, clock: _Clock, warnings: List[str]
) -> None:
    engine.connect().close()
    detached = engine.connect()
    detached.detach()
    clock.now += LEAK_AFTER * 2
    monitor.refresh()
    assert warnings == []
    detached.close()


def test_zero_turns_leak_reports_off(
    engine: Engine, clock: _Clock, warnings: List[str]
) -> None:
    monitor = PoolMonitor(leak_after=0)
    monitor.watch("primary", engine)
    with engine.connect():
        clock.now += 10_000
        monitor.refresh()
    assert warnings == []


def test_a_checkout_refreshes_now_and_then(
    monitor: PoolMonitor,
    engine: Engine,
    clock: _Clock,
    metrics: InMemoryMetricsBackend,
) -> None:
    engine.connect().close()
    assert metrics.gauges == {}
    clock.now += REFRESH_SECONDS
    engine.connect().close()
    assert metrics.gauges[("database_pool_in_use", LABEL)] == 1


def test_a_failing_backend_does_not_fail_the_checkout(
    monitor: PoolMonitor,
    engine: Engine,
    clock: _Clock,
    metrics: InMemoryMetricsBackend,
    warnings: List[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken(*args: Any) -> None:
        raise RuntimeError("no metrics today")

    monkeypatch.setattr(metrics, "gauge", broken)
    clock.now += REFRESH_SECONDS
    with engine.connect() as connection:
        assert connection.execute(text("SELECT 1")).scalar() == 1
    assert len(warnings) == 1


def test_an_async_pool_is_watched_too(tmp_path: Path) -> None:
    async def held_and_after() -> List[int]:
        engine = create_async_engine(
            f"sqlite+aiosqlite:///{tmp_path / 'async.db'}", pool_size=1
        )
        monitor = PoolMonitor(leak_after=LEAK_AFTER)
        monitor.watch("primary_async", engine)
        async with engine.connect():
            during = monitor.status()[0].in_use
        after = monitor.status()[0].in_use
        await engine.dispose()
        return [during, after]

    assert asyncio.run(held_and_after()) == [1, 0]


def test_a_pool_without_a_size_is_left_out(tmp_path: Path) -> None:
    engine = create_engine(f"sqlite:///{tmp_path / 'null.db'}", poolclass=NullPool)
    monitor = PoolMonitor(leak_after=LEAK_AFTER)
    monitor.watch("primary", engine)
    engine.connect().close()
    assert monitor.status() == []


@pytest.mark.parametrize(
    "raw, seconds", [("", LEAK_SECONDS_DEFAULT), ("0", 0.0), ("2.5", 2.5)]
)
def test_the_setting(monkeypatch: pytest.MonkeyPatch, raw: str, seconds: float) -> None:
    monkeypatch.setattr(Environment.settings, "DATABASE_POOL_LEAK_SECONDS", raw)
    assert leak_seconds() == seconds


@pytest.mark.parametrize("raw", ["-1", "soon", "nan", "inf"])
def test_a_setting_that_is_no_duration_is_refused(
    monkeypatch: pytest.MonkeyPatch, raw: str
) -> None:
    monkeypatch.setattr(Environment.settings, "DATABASE_POOL_LEAK_SECONDS", raw)
    with pytest.raises(ValueError, match="DATABASE_POOL_LEAK_SECONDS"):
        leak_seconds()
