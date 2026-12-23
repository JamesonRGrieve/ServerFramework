# SPDX-License-Identifier: AGPL-3.0-or-later
"""A background service declared ``once_per_server`` runs in one worker.

``RUN_BACKGROUND_SERVICES`` starts every service in each worker process, so a
poll or a batch sent to a paid endpoint ran once per worker (Zephyrex RPG
Wiki, 2026-12-23: eight workers would have sent the same batch eight times).
Two services standing in for two workers share one database here; the file
lock is per open file, so two in one process contend as two processes do."""

import asyncio
from typing import Any, List

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from zephyrex.database.StaticPermissions import ROOT_ID
from zephyrex.lib.AdvisoryLock import OncePerServerLock
from zephyrex.logic.AbstractService import AbstractService, ScheduledService


@pytest.fixture
def engine(tmp_path: Any) -> Any:
    made = create_engine(f"sqlite:///{tmp_path / 'server.sqlite'}")
    yield made
    made.dispose()


class _Once(AbstractService):
    once_per_server = True
    once_per_server_retry_seconds = 0.0

    def __init__(self, engine: Any) -> None:
        super().__init__(ROOT_ID, db=Session(bind=engine), interval_seconds=0)
        self.passes = 0

    def update(self) -> None:
        self.passes += 1


class _Everywhere(AbstractService):
    def __init__(self, engine: Any) -> None:
        super().__init__(ROOT_ID, db=Session(bind=engine), interval_seconds=0)
        self.passes = 0

    def update(self) -> None:
        self.passes += 1


class _OnceScheduled(ScheduledService):
    once_per_server = True
    once_per_server_retry_seconds = 0.0

    def __init__(self, engine: Any) -> None:
        super().__init__(ROOT_ID, db=Session(bind=engine), interval_seconds=0)
        self.passes = 0

    def update(self) -> None:
        self.passes += 1


async def _run(services: List[AbstractService], seconds: float) -> None:
    tasks = []
    for service in services:
        service.start()
        tasks.append(asyncio.create_task(service.run_service_loop()))
    await asyncio.sleep(seconds)
    for service in services:
        service.running = False
    await asyncio.gather(*tasks)


def test_one_worker_holds_a_named_lock(engine: Any) -> None:
    first, second = OncePerServerLock("job"), OncePerServerLock("job", 0)
    try:
        assert first.held(engine) is True
        assert first.held(engine) is True, "the holder keeps it"
        assert second.held(engine) is False
        assert OncePerServerLock("another job").held(engine) is True
    finally:
        first.release()
        second.release()


def test_the_lock_is_per_database(engine: Any, tmp_path: Any) -> None:
    elsewhere = create_engine(f"sqlite:///{tmp_path / 'other.sqlite'}")
    here, there = OncePerServerLock("job"), OncePerServerLock("job")
    try:
        assert here.held(engine) and there.held(elsewhere)
    finally:
        here.release()
        there.release()
        elsewhere.dispose()


def test_another_worker_takes_over_once_the_holder_lets_go(engine: Any) -> None:
    holder, waiting = OncePerServerLock("job"), OncePerServerLock("job", 0)
    try:
        assert holder.held(engine) and not waiting.held(engine)
        holder.release()
        assert waiting.held(engine) is True
        assert holder.held(engine) is False
    finally:
        holder.release()
        waiting.release()


def test_a_worker_that_lost_asks_again_only_after_its_wait(engine: Any) -> None:
    holder, waiting = OncePerServerLock("job"), OncePerServerLock("job", 3600)
    try:
        assert holder.held(engine) and not waiting.held(engine)
        holder.release()
        assert waiting.held(engine) is False, "asked again inside retry_seconds"
    finally:
        holder.release()
        waiting.release()


class _Unreachable:
    class dialect:
        name = "postgresql"

    def connect(self) -> Any:
        raise ConnectionError("database away")


def test_an_error_while_asking_is_not_this_pass() -> None:
    assert OncePerServerLock("job").held(_Unreachable()) is False


class _PgResult:
    def __init__(self, value: bool) -> None:
        self.value = value

    def scalar(self) -> bool:
        return self.value


class _PgConnection:
    def __init__(self, wins: bool, seen: List[str]) -> None:
        self.wins, self.seen = wins, seen
        self.detached = self.closed = False

    def execution_options(self, **options: Any) -> "_PgConnection":
        self.seen.append(f"options {options}")
        return self

    def execute(self, statement: Any, parameters: Any = None) -> _PgResult:
        self.seen.append(f"{statement} {parameters}")
        return _PgResult(self.wins)

    def detach(self) -> None:
        self.detached = True

    def close(self) -> None:
        self.closed = True


class _Postgres:
    class dialect:
        name = "postgresql"

    def __init__(self, wins: bool) -> None:
        self.wins = wins
        self.seen: List[str] = []
        self.connections: List[_PgConnection] = []

    def connect(self) -> _PgConnection:
        connection = _PgConnection(self.wins, self.seen)
        self.connections.append(connection)
        return connection


def test_on_postgres_the_winner_keeps_a_session_lock_out_of_the_pool() -> None:
    won, lost = _Postgres(wins=True), _Postgres(wins=False)
    winner, loser = OncePerServerLock("job"), OncePerServerLock("job")
    assert winner.held(won) is True
    assert loser.held(lost) is False
    assert any("pg_try_advisory_lock(hashtext(:name))" in s for s in won.seen)
    assert any("{'name': 'job'}" in s for s in won.seen)
    assert any("AUTOCOMMIT" in s for s in won.seen)
    assert won.connections[0].detached and not won.connections[0].closed
    assert lost.connections[0].closed and not lost.connections[0].detached
    winner.release()
    assert won.connections[0].closed, "releasing ends the session, and the lock"


def test_a_once_per_server_service_runs_in_one_worker(engine: Any) -> None:
    workers = [_Once(engine), _Once(engine)]
    asyncio.run(_run(list(workers), 0.3))
    ran = [worker for worker in workers if worker.passes]
    assert len(ran) == 1, [worker.passes for worker in workers]
    for worker in workers:
        worker.cleanup()


def test_another_worker_takes_the_service_over_when_it_stops(engine: Any) -> None:
    first, second = _Once(engine), _Once(engine)

    async def scenario() -> None:
        first.start()
        task = asyncio.create_task(first.run_service_loop())
        await asyncio.sleep(0.2)
        first.stop()
        await task
        await _run([second], 0.3)

    asyncio.run(scenario())
    assert first.passes > 0
    assert second.passes > 0, "the lock was not given up on stop"
    second.cleanup()


def _free(engine: Any, service: AbstractService) -> bool:
    probe = OncePerServerLock(service.once_per_server_name, 0)
    try:
        return probe.held(engine)
    finally:
        probe.release()


def test_a_turn_check_that_races_stop_gives_the_lock_back(engine: Any) -> None:
    # zxs-full-27: the loop's turn check runs on a worker thread; when stop()
    # gave the lock up mid-check, the check took it back and the stopped
    # service held it for the rest of its process.
    service = _Once(engine)
    service.start()
    service.stop()
    assert service.is_this_workers_turn() is False, "a stopped service's turn"
    assert _free(engine, service), "a stopped service took the lock back"


@pytest.mark.parametrize("kind", [_Once, _OnceScheduled])
def test_a_loop_that_ends_gives_the_lock_up(engine: Any, kind: Any) -> None:
    # Ended without stop(): running cleared, as on too many failures.
    service = kind(engine)
    asyncio.run(_run([service], 0.2))
    assert service.passes > 0
    assert _free(engine, service), "the loop ended and kept the lock"


def test_a_service_without_the_flag_runs_in_every_worker(engine: Any) -> None:
    workers = [_Everywhere(engine), _Everywhere(engine)]
    asyncio.run(_run(list(workers), 0.2))
    assert all(worker.passes for worker in workers)


def test_a_scheduled_service_honours_the_flag(engine: Any) -> None:
    workers = [_OnceScheduled(engine), _OnceScheduled(engine)]
    asyncio.run(_run(list(workers), 0.3))
    assert len([worker for worker in workers if worker.passes]) == 1
    for worker in workers:
        worker.cleanup()


class _Manager:
    def __init__(self, engine: Any) -> None:
        self.engine = engine

    def get_session(self) -> Session:
        return Session(bind=self.engine)


class _Registry:
    def __init__(self, engine: Any) -> None:
        self.DB = type("DB", (), {"manager": _Manager(engine)})()


class _ExtensionStyle(AbstractService):
    """Built as an extension's services are: a model registry, no session."""

    once_per_server = True
    once_per_server_retry_seconds = 0.0

    def __init__(self, model_registry: Any) -> None:
        super().__init__(ROOT_ID, interval_seconds=0)
        self.model_registry = model_registry
        self.passes = 0

    def update(self) -> None:
        self.passes += 1


def test_an_extensions_service_asks_on_its_registrys_database(engine: Any) -> None:
    workers = [_ExtensionStyle(_Registry(engine)), _ExtensionStyle(_Registry(engine))]
    asyncio.run(_run(list(workers), 0.3))
    assert len([worker for worker in workers if worker.passes]) == 1
    for worker in workers:
        worker.cleanup()


def test_a_service_with_no_database_says_so() -> None:
    with pytest.raises(RuntimeError, match="no database"):
        _ExtensionStyle(None).is_this_workers_turn()


def test_the_flag_is_refused_on_a_loop_that_never_asks() -> None:
    with pytest.raises(TypeError, match="once_per_server"):

        class _OwnLoop(AbstractService):
            once_per_server = True

            async def run_service_loop(self) -> None:
                return None

            def update(self) -> None:
                return None
