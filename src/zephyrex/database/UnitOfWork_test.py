# SPDX-License-Identifier: AGPL-3.0-or-later
"""``DatabaseManager.unit_of_work``: several manager writes, one transaction."""

from __future__ import annotations

import asyncio
import gc
import contextvars
import threading
import uuid
from typing import Any, List

import pytest

from zephyrex.database import UnitOfWork as uow
from zephyrex.database.ReadReplica import primary_write_seen, set_read_only
from zephyrex.database.RequestSessions import RequestSessionScope
from zephyrex.lib.Environment import env
from zephyrex.logic.BLL_Auth import TeamManager


def _teams(model_registry: Any) -> TeamManager:
    return TeamManager(model_registry=model_registry, requester_id=env("ROOT_ID"))


def _named(model_registry: Any, name: str) -> list:
    return _teams(model_registry).list(name=name)


def _name() -> str:
    return f"unit-{uuid.uuid4().hex[:8]}"


def _recorded(monkeypatch: pytest.MonkeyPatch, level: str) -> List[str]:
    # The logger UnitOfWork itself holds: another test may rebind the
    # module-level name this file imported.
    logger = uow.logger
    lines: List[str] = []
    original = getattr(logger, level)

    def record(message: Any, *args: Any, **kwargs: Any) -> None:
        lines.append(str(message) % args if args else str(message))
        original(message, *args, **kwargs)

    monkeypatch.setattr(logger, level, record)
    return lines


def test_writes_commit_together_on_a_clean_exit(model_registry):
    first, second = _name(), _name()
    with model_registry.database_manager.unit_of_work():
        teams = _teams(model_registry)
        teams.create(name=first)
        teams.create(name=second)
        assert teams.list(name=first)[0].name == first  # read-your-writes
    assert len(_named(model_registry, first)) == 1
    assert len(_named(model_registry, second)) == 1


def test_an_error_rolls_every_write_back(model_registry):
    first, second = _name(), _name()
    with pytest.raises(RuntimeError, match="midway"):
        with model_registry.database_manager.unit_of_work():
            _teams(model_registry).create(name=first)
            _teams(model_registry).create(name=second)
            raise RuntimeError("midway")
    assert _named(model_registry, first) == []
    assert _named(model_registry, second) == []


def test_a_manager_made_before_the_unit_joins_it(model_registry):
    name = _name()
    teams = _teams(model_registry)
    teams.list(name="warm-up")  # its own session exists before the unit
    with pytest.raises(RuntimeError):
        with model_registry.database_manager.unit_of_work():
            teams.create(name=name)
            raise RuntimeError("stop")
    assert _named(model_registry, name) == []
    teams.create(name=name)  # its own session again, outside the unit
    assert len(_named(model_registry, name)) == 1


def test_a_nested_unit_is_a_savepoint(model_registry):
    kept, dropped = _name(), _name()
    db_manager = model_registry.database_manager
    with db_manager.unit_of_work():
        _teams(model_registry).create(name=kept)
        with pytest.raises(RuntimeError):
            with db_manager.unit_of_work():
                _teams(model_registry).create(name=dropped)
                raise RuntimeError("inner only")
        assert _teams(model_registry).list(name=dropped) == []
    assert len(_named(model_registry, kept)) == 1
    assert _named(model_registry, dropped) == []


def test_only_the_outermost_unit_commits(model_registry):
    name = _name()
    db_manager = model_registry.database_manager
    with pytest.raises(RuntimeError):
        with db_manager.unit_of_work():
            with db_manager.unit_of_work():
                _teams(model_registry).create(name=name)
            raise RuntimeError("outer fails after the inner one ended")
    assert _named(model_registry, name) == []


def test_another_thread_cannot_join_the_unit(model_registry):
    db_manager = model_registry.database_manager
    errors: List[BaseException] = []
    with db_manager.unit_of_work():
        context = contextvars.copy_context()

        def other() -> None:
            try:
                context.run(db_manager.get_session)
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        thread = threading.Thread(target=other)
        thread.start()
        thread.join()
    assert len(errors) == 1 and "bound to the thread" in str(errors[0])


# Work the sync bridge drives while its caller waits joins the caller's unit
# (2026-12-22, Zephyreader via card 255): an eraser awaiting an ability
# whose steps run on worker threads raised "bound to the thread".


def _create_on_another_thread(model_registry: Any, name: str) -> Any:
    async def work() -> None:
        await asyncio.to_thread(_teams(model_registry).create, name=name)

    return work()


def test_bridged_work_joins_the_unit_on_the_callers_thread(model_registry):
    from zephyrex.logic.AbstractLogicManager.manager import _cache_sync_run

    name = _name()
    with pytest.raises(RuntimeError, match="after the bridge"):
        with model_registry.database_manager.unit_of_work():
            _cache_sync_run(_create_on_another_thread(model_registry, name))
            assert len(_teams(model_registry).list(name=name)) == 1
            raise RuntimeError("after the bridge")
    assert _named(model_registry, name) == []  # rolled back with the unit


def test_unbounded_bridged_work_from_a_running_loop_joins_the_unit(model_registry):
    from zephyrex.logic.AbstractLogicManager.manager import _cache_sync_run

    name = _name()

    async def caller() -> None:
        # Sync code on the loop's own thread: the bridge's worker drives it.
        with model_registry.database_manager.unit_of_work():
            _cache_sync_run(
                _create_on_another_thread(model_registry, name), timeout=None
            )
            assert len(_teams(model_registry).list(name=name)) == 1
            raise RuntimeError("after the bridge")

    with pytest.raises(RuntimeError, match="after the bridge"):
        asyncio.run(caller())
    assert _named(model_registry, name) == []


def test_a_bridge_with_a_timeout_runs_outside_the_unit(model_registry):
    from zephyrex.logic.AbstractLogicManager.manager import _cache_sync_run

    db_manager = model_registry.database_manager

    async def unit_seen() -> Any:
        return uow.current_unit(db_manager)

    async def caller() -> Any:
        with db_manager.unit_of_work() as unit:
            assert unit.lent == 0
            return _cache_sync_run(unit_seen(), timeout=30)

    assert asyncio.run(caller()) is None


def test_the_loan_ends_with_the_bridge(model_registry):
    from zephyrex.logic.AbstractLogicManager.manager import _cache_sync_run

    db_manager = model_registry.database_manager
    errors: List[BaseException] = []

    async def keep_context() -> contextvars.Context:
        return contextvars.copy_context()

    with db_manager.unit_of_work() as unit:
        context = _cache_sync_run(keep_context())
        assert unit.lent == 0

        def later() -> None:
            try:
                context.run(db_manager.get_session)
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        thread = threading.Thread(target=later)
        thread.start()
        thread.join()
    assert len(errors) == 1 and "bound to the thread" in str(errors[0])


def test_async_sessions_are_refused_inside_a_unit(model_registry):
    db_manager = model_registry.database_manager
    with db_manager.unit_of_work():
        with pytest.raises(RuntimeError, match="do not join a unit of work"):
            db_manager._select_async_session_factory()
    db_manager._select_async_session_factory()  # fine again outside


def test_after_hooks_run_after_commit_and_are_dropped_on_rollback(model_registry):
    from zephyrex.logic.AbstractLogicManager import HookTiming, hook_bll

    ran: List[str] = []
    db_manager = model_registry.database_manager

    @hook_bll(TeamManager.create, timing=HookTiming.AFTER)
    def note_unit_team(context) -> None:
        # Runs outside the unit: the team is committed and visible.
        ran.append(_named(model_registry, context.result.name)[0].name)

    try:
        committed = _name()
        with db_manager.unit_of_work():
            _teams(model_registry).create(name=committed)
            assert ran == []
        assert ran == [committed]

        with pytest.raises(RuntimeError):
            with db_manager.unit_of_work() as unit:
                _teams(model_registry).create(name=_name())
                raise RuntimeError("roll back")
        assert ran == [committed]
        assert any("note_unit_team" in label for label in unit.dropped)
    finally:
        registry = TeamManager._hook_registry
        after = registry.hooks["create"]["after"]
        after[:] = [h for h in after if h["func"] is not note_unit_team]
        registry._invalidate()


def test_outside_a_unit_after_hooks_still_run_inline(model_registry):
    """The guarantee for every existing caller: with no unit open, an AFTER
    hook runs inside the manager call, before it returns, as it always has."""
    from zephyrex.logic.AbstractLogicManager import HookTiming, hook_bll

    ran: List[str] = []
    db_manager = model_registry.database_manager

    @hook_bll(TeamManager.create, timing=HookTiming.AFTER)
    def note_inline_team(context) -> None:
        assert uow.current_unit(db_manager) is None
        ran.append(context.result.name)

    try:
        name = _name()
        _teams(model_registry).create(name=name)
        assert ran == [name]  # already ran, before create returned
    finally:
        registry = TeamManager._hook_registry
        after = registry.hooks["create"]["after"]
        after[:] = [h for h in after if h["func"] is not note_inline_team]
        registry._invalidate()


def test_after_commit_work_from_a_nested_unit_waits_for_the_outer_commit(
    model_registry,
):
    ran: List[str] = []
    db_manager = model_registry.database_manager
    with db_manager.unit_of_work():
        with db_manager.unit_of_work() as inner:
            inner.after_commit(lambda: ran.append("inner"))
        assert ran == []
    assert ran == ["inner"]


def test_a_failing_after_commit_callback_does_not_undo_the_commit(
    model_registry, monkeypatch
):
    errors = _recorded(monkeypatch, "error")
    name = _name()
    with model_registry.database_manager.unit_of_work() as unit:
        _teams(model_registry).create(name=name)

        def boom() -> None:
            raise ValueError("mail server down")

        unit.after_commit(boom, "send-mail")
    assert len(_named(model_registry, name)) == 1
    assert any("send-mail" in line and "mail server down" in line for line in errors)


def test_reads_stay_on_primary_inside_and_after(model_registry):
    db_manager = model_registry.database_manager

    def run() -> None:
        with db_manager.unit_of_work() as unit:
            set_read_only(True)
            try:
                assert db_manager._select_session_factory() is unit.session_factory
                _teams(model_registry).create(name=_name())
            finally:
                set_read_only(False)
        assert primary_write_seen()

    contextvars.copy_context().run(run)


def test_rollback_scope_cannot_open_inside_a_unit(model_registry):
    db_manager = model_registry.database_manager
    with db_manager.unit_of_work():
        with pytest.raises(RuntimeError, match="inside a unit of work"):
            with db_manager.rollback_scope():
                pass


def test_a_unit_inside_a_rollback_scope_rolls_back_with_it(model_registry):
    name = _name()
    db_manager = model_registry.database_manager
    with db_manager.rollback_scope() as scope:
        with db_manager.unit_of_work() as unit:
            assert unit.commits is False
            _teams(model_registry).create(name=name)
        assert _teams(model_registry).list(name=name)[0].name == name
    assert _named(model_registry, name) == []
    assert scope.state == "rolled_back"


def test_a_nested_unit_keeps_its_writes_until_a_non_committing_outer_ends(
    model_registry,
):
    """A nested unit's clean exit releases its savepoint even when the
    outer unit does not commit: its writes stay visible inside the outer
    unit, and go only when the outer rolls back. (It rolled the savepoint
    back, so the writes vanished as soon as the nested unit ended.)"""
    name = _name()
    db_manager = model_registry.database_manager
    # The non-committing outer unit the rollback scope is built on, without
    # the scope's manager-wide binding (the dry-run case is tested above).
    with db_manager._unit(commit=False) as outer:
        assert outer.commits is False
        with db_manager.unit_of_work() as nested:
            assert nested.commits is False
            _teams(model_registry).create(name=name)
        assert nested.state == "committed"
        assert _teams(model_registry).list(name=name)[0].name == name
    assert outer.state == "rolled_back"
    assert _named(model_registry, name) == []


def test_a_unit_left_open_at_request_end_is_rolled_back(model_registry, monkeypatch):
    errors = _recorded(monkeypatch, "error")
    name = _name()
    db_manager = model_registry.database_manager
    left: List[Any] = []
    held: List[Any] = []

    async def app(scope, receive, send):
        from starlette.concurrency import run_in_threadpool

        def endpoint() -> None:
            unit_cm = db_manager.unit_of_work()
            # Never exited, and held (as a dependency that never resumed
            # holds it): a dropped one is collected and rolled back at once.
            held.append(unit_cm)
            left.append(unit_cm.__enter__())
            _teams(model_registry).create(name=name)

        await run_in_threadpool(endpoint)

    async def receive():
        return {"type": "http.request"}

    async def send(message):
        return None

    asyncio.run(RequestSessionScope(app)({"type": "http"}, receive, send))

    assert left[0].state == "rolled_back"
    assert _named(model_registry, name) == []
    assert any("still open when its request ended" in line for line in errors)


def test_a_unit_entered_and_dropped_is_rolled_back_and_logged(
    model_registry, monkeypatch
):
    errors = _recorded(monkeypatch, "error")
    name = _name()

    def abandon() -> Any:
        unit_cm = model_registry.database_manager.unit_of_work()
        unit = unit_cm.__enter__()  # never exited; dropped on return
        _teams(model_registry).create(name=name)
        return unit

    unit = abandon()
    gc.collect()
    assert unit.state == "rolled_back"
    assert _named(model_registry, name) == []
    assert any("abandoned without being exited" in line for line in errors)


def test_a_long_unit_warns(model_registry, monkeypatch):
    warnings = _recorded(monkeypatch, "warning")
    monkeypatch.setattr(uow, "warn_seconds", lambda: 0.0)
    with model_registry.database_manager.unit_of_work():
        pass
    assert any("DATABASE_UNIT_OF_WORK_WARN_SECONDS" in line for line in warnings)


class _FailingMetadata:
    def list(self, **kwargs: Any) -> list:
        return []

    def create(self, **kwargs: Any) -> Any:
        raise RuntimeError("metadata write failed")


def test_a_team_is_never_left_without_its_first_admin(model_registry, monkeypatch):
    from zephyrex.logic.BLL_Auth.user_team import UserTeamManager

    def fail(self: Any, **kwargs: Any) -> Any:
        raise RuntimeError("membership write failed")

    name = _name()
    monkeypatch.setattr(UserTeamManager, "create", fail)
    with pytest.raises(Exception, match="membership write failed"):
        _teams(model_registry).create(name=name)
    monkeypatch.undo()
    assert _named(model_registry, name) == []


def test_a_team_and_its_metadata_change_together(model_registry, monkeypatch):
    name, renamed = _name(), _name()
    team = _teams(model_registry).create(name=name)
    monkeypatch.setattr(
        TeamManager, "team_metadata", property(lambda self: _FailingMetadata())
    )
    with pytest.raises(Exception, match="metadata write failed"):
        _teams(model_registry).update(team.id, name=renamed, colour="teal")
    monkeypatch.undo()
    assert _named(model_registry, renamed) == []
    assert len(_named(model_registry, name)) == 1
