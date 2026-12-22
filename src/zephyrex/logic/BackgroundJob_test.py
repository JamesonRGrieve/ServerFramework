# SPDX-License-Identifier: AGPL-3.0-or-later
"""A background job reports on its row, beats while it runs, records its
result or error, and a dead one is failed and undone (zephyrex-rpg-wiki's
campaign start, 2026-12-04)."""

import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Dict, Iterator, List

import pytest

from zephyrex.logic.BackgroundJob import (
    DONE,
    FAILED,
    FAILED_MESSAGE,
    RUNNING,
    BackgroundJobMixinModel,
    JobCancelled,
    JobError,
    JobStore,
    check_stale,
    is_stale,
    start_job,
)


@pytest.fixture(autouse=True)
def _no_remembered_suspects() -> Iterator[None]:
    """A stale check remembers, per process, the rows it proved writable;
    tests reuse row ids, so each starts with none."""
    from zephyrex.logic import BackgroundJob

    BackgroundJob._suspects.clear()
    yield
    BackgroundJob._suspects.clear()


class _Row:
    def __init__(self) -> None:
        self.fields: Dict[str, Any] = {"state": RUNNING}
        self.writes: List[Dict[str, Any]] = []
        self.lock = threading.Lock()

    def write(self, fields: Dict[str, Any]) -> None:
        with self.lock:
            self.writes.append(dict(fields))
            self.fields.update(fields)


def test_a_job_reports_beats_and_records_its_result():
    row = _Row()

    def work(job):
        job.report(step="copy", done=1, total=2)
        time.sleep(0.2)
        job.report(step="link", done=2)
        return {"campaign_id": "c1"}

    start_job("j1", work, row.write, heartbeat_seconds=0.05).join(5)

    assert row.fields["state"] == DONE
    assert row.fields["result"] == {"campaign_id": "c1"}
    assert (row.fields["done"], row.fields["total"]) == (2, 2)
    beats = [w for w in row.writes if set(w) == {"heartbeat_at", "step"}]
    assert beats and beats[0]["step"] == "copy"


def test_a_failing_job_records_its_error():
    """A JobError's message is written for the row's reader and shown."""
    row = _Row()

    def work(job):
        raise JobError("scenario gone")

    start_job("j2", work, row.write, heartbeat_seconds=10).join(5)
    assert row.fields["state"] == FAILED
    assert row.fields["error"] == "scenario gone"


# What an unexpected failure can carry, which the job's GET must never return.
_INTERNAL = '(psycopg.errors.UndefinedTable) relation "campaign_private" at /srv/app'


def _without_detail(error: str) -> str:
    """The reference in a generic failure message, after checking it holds
    none of the failure's own text."""
    assert _INTERNAL not in error and "psycopg" not in error and "/srv" not in error
    assert "reference " in error
    reference = error.rsplit("reference ", 1)[1].rstrip(")")
    assert reference
    return reference


def test_an_unexpected_failure_keeps_its_detail_off_the_row():
    """Any other exception's text (SQL, paths, a provider's answer) stays in
    the log: the row, which the job's GET returns, says only that the job
    failed and gives the reference its log entry carries."""
    from zephyrex.lib.RequestContext import set_correlation_id

    row = _Row()

    def work(job):
        raise RuntimeError(_INTERNAL)

    set_correlation_id("corr-123")
    try:
        start_job("j2b", work, row.write, heartbeat_seconds=10).join(5)
    finally:
        set_correlation_id(None)
    assert row.fields["state"] == FAILED
    assert row.fields["error"].startswith(FAILED_MESSAGE)
    assert _without_detail(row.fields["error"]) == "corr-123"


def test_a_failed_undo_keeps_its_detail_off_the_row():
    store = _Store(_stale_row())

    def undo(_row: Any) -> str:
        raise RuntimeError(_INTERNAL)

    assert _settle(store, undo)
    _without_detail(store.fields["error"])
    assert "undoing it failed" in store.fields["error"]


def test_a_failed_undo_with_a_job_error_says_why():
    store = _Store(_stale_row())

    def undo(_row: Any) -> str:
        raise JobError("the copy's files were already gone")

    assert _settle(store, undo)
    assert store.fields["error"].endswith(
        "; undoing it failed (the copy's files were already gone)"
    )


def test_the_job_thread_drops_the_request_deadline():
    from zephyrex.lib.RequestContext import (
        get_request_deadline,
        set_request_deadline_ms,
    )

    seen = []
    set_request_deadline_ms(50)
    try:
        start_job(
            "j3", lambda job: seen.append(get_request_deadline()), lambda f: None
        ).join(5)
    finally:
        set_request_deadline_ms(None)
    assert seen == [None]


def _stale_row(**fields):
    old = datetime.now(timezone.utc) - timedelta(minutes=10)
    return SimpleNamespace(
        id="dead",
        state=RUNNING,
        heartbeat_at=old.replace(tzinfo=None),  # naive is read as UTC
        updated_at=None,
        step="copy",
        done=3,
        total=9,
        **fields,
    )


class _Store(JobStore):
    """A job's row in memory with a version, as a table holds it: every
    write moves the version, and ``write_if`` writes only at the version
    its row was read at."""

    def __init__(self, row: Any) -> None:
        self.fields: Dict[str, Any] = dict(vars(row))
        self.version = 0
        self.writes: List[Dict[str, Any]] = []
        self.lock = threading.Lock()
        self.blocked = False
        super().__init__(self._read, self._write, self._write_if)

    def _read(self) -> Any:
        with self.lock:
            return SimpleNamespace(version=self.version, **self.fields)

    def _apply(self, fields: Dict[str, Any]) -> None:
        if self.blocked:
            raise TimeoutError("writes are stalled")
        self.writes.append(dict(fields))
        self.fields.update(fields)
        self.version += 1

    def _write(self, fields: Dict[str, Any]) -> None:
        with self.lock:
            self._apply(fields)

    def _write_if(self, seen: Any, fields: Dict[str, Any]) -> bool:
        with self.lock:
            if seen.version != self.version:
                return False
            self._apply(fields)
            return True


def _settle(store: _Store, on_stale: Any = None, **options: Any) -> bool:
    """Two stale checks, each on the row as it then stands, with no wait
    between them (heartbeat 0): the first proves the row writable, the
    second decides."""
    options.setdefault("heartbeat_seconds", 0)
    assert not check_stale(store.read(), store, on_stale, **options)
    return check_stale(store.read(), store, on_stale, **options)


def test_a_dead_job_is_failed_and_undone():
    store = _Store(_stale_row())
    undone = []

    assert _settle(
        store, lambda r: undone.append(r.id) or "the partial copy was undone"
    )
    assert undone == ["dead"]
    failing = next(w for w in store.writes if w.get("state") == FAILED)
    assert "stopped at copy (3 of 9)" in failing["error"]
    assert store.fields["state"] == FAILED
    assert store.fields["error"].endswith("; the partial copy was undone")


def test_the_first_stale_check_only_proves_the_row_writable():
    """The first sight of an old beat writes that same beat back and fails
    nothing: what it says is unchanged."""
    store = _Store(_stale_row())
    beat = store.fields["heartbeat_at"]

    assert not check_stale(store.read(), store, heartbeat_seconds=0)
    assert store.fields["state"] == RUNNING
    assert store.writes == [{"heartbeat_at": beat.replace(tzinfo=timezone.utc)}]


def test_a_beat_between_the_checks_keeps_the_job():
    """RPG dev, 2026-12-22: writes stalled for minutes, then the job beat
    again and finished. A beat after the first check is the job alive."""
    store = _Store(_stale_row())
    undone = []

    assert not check_stale(store.read(), store, undone.append, heartbeat_seconds=0)
    store.write({"heartbeat_at": datetime.now(timezone.utc)})
    assert not check_stale(store.read(), store, undone.append, heartbeat_seconds=0)
    assert (store.fields["state"], undone) == (RUNNING, [])


def test_a_write_after_the_read_keeps_the_job():
    """The failing write is held to the row the check read: a beat, report
    or outcome written since wins, and nothing is undone."""
    store = _Store(_stale_row())
    undone = []

    assert not check_stale(store.read(), store, undone.append, heartbeat_seconds=0)
    read = store.read()
    store.write({"step": "link"})  # the job reports, still on its old beat
    assert not check_stale(read, store, undone.append, heartbeat_seconds=0)
    assert (store.fields["state"], undone) == (RUNNING, [])


def test_nothing_is_decided_while_writes_are_stalled():
    """While the row takes no writes, the missing beat may be the stall:
    the check proves nothing, so it never fails the job."""
    store = _Store(_stale_row())
    undone = []

    store.blocked = True
    for _ in range(3):
        assert not check_stale(store.read(), store, undone.append, heartbeat_seconds=0)
    assert (store.fields["state"], undone) == (RUNNING, [])
    store.blocked = False
    assert _settle(store, lambda r: undone.append(r.id))
    assert undone == ["dead"]


def test_the_wait_is_two_heartbeats_after_the_row_proved_writable():
    store = _Store(_stale_row())

    assert not check_stale(store.read(), store, heartbeat_seconds=60)
    assert not check_stale(store.read(), store, heartbeat_seconds=60)
    assert store.fields["state"] == RUNNING


def test_a_bare_write_is_refused():
    """A failing write that cannot be held to the row read is how a live
    job was failed: the stale check takes only a JobStore."""
    with pytest.raises(TypeError):
        check_stale(_stale_row(), lambda fields: None)  # type: ignore[arg-type]


def _running_row(job_id: str) -> Any:
    return SimpleNamespace(
        id=job_id,
        state=RUNNING,
        heartbeat_at=datetime.now(timezone.utc),
        updated_at=None,
        step=None,
        done=None,
        total=None,
        error=None,
        result=None,
    )


def test_a_job_whose_row_was_failed_stops_and_leaves_it_failed():
    """A job learns at its next beat that its row was failed, stops at its
    next report, and writes no outcome over the failure: the undo may be
    deleting what it made."""
    store = _Store(_running_row("stopped"))
    reports = []
    stopped = []

    def work(job):
        try:
            for done in range(500):
                job.report(step="copy", done=done)
                reports.append(done)
                time.sleep(0.01)
        except JobCancelled:
            stopped.append(True)
            raise
        return {"campaign_id": "c1"}

    thread = start_job("stopped", work, store, heartbeat_seconds=0.05)
    while not reports:
        time.sleep(0.01)
    store.write({"state": FAILED, "error": "declared dead"})
    thread.join(5)

    assert stopped == [True]
    assert len(reports) < 500
    assert (store.fields["state"], store.fields["error"]) == (FAILED, "declared dead")
    assert store.fields["result"] is None


def test_an_outcome_is_written_only_while_the_row_is_running():
    """A job that ends after its row was failed (between beats) leaves the
    failure as it is."""
    store = _Store(_running_row("late"))

    def work(job):
        store.write({"state": FAILED, "error": "declared dead"})
        return {"campaign_id": "c1"}

    start_job("late", work, store, heartbeat_seconds=10).join(5)
    assert (store.fields["state"], store.fields["error"]) == (FAILED, "declared dead")
    assert store.fields["result"] is None


def test_done_clears_an_earlier_error():
    """RPG dev, 2026-12-22: start 84b040fe finished 13 of 13 with a stale
    check's error still on its row."""
    store = _Store(_running_row("cleared"))
    store.fields["error"] = "an earlier message"

    start_job("cleared", lambda job: {"ok": True}, store, heartbeat_seconds=10).join(5)
    assert (store.fields["state"], store.fields["error"]) == (DONE, None)
    plain = _Row()
    start_job(
        "cleared-plain", lambda job: None, plain.write, heartbeat_seconds=10
    ).join(5)
    assert plain.writes[-1]["error"] is None


@contextmanager
def _team_store(server: Any, model_registry: Any) -> Iterator[Any]:
    """A real table's row through JobStore.for_manager: a team, whose
    description is an optional text column like a job's error."""
    from zephyrex.logic.BLL_Auth import TeamManager
    from zephyrex.testing.factories import create_team, create_user

    owner = create_user(server)
    team = create_team(server, owner.id, name="Job store probe")

    def manager() -> Any:
        return TeamManager(requester_id=owner.id, model_registry=model_registry)

    yield manager, team.id, JobStore.for_manager(manager, team.id)


def test_a_manager_store_writes_only_at_the_version_read(
    server: Any, model_registry: Any
) -> None:
    with _team_store(server, model_registry) as (manager, team_id, store):
        seen = store.read()
        store.write({"description": "moved on"})
        assert not store.write_if(seen, {"description": "from the old read"})
        assert manager().get(id=str(team_id)).description == "moved on"
        assert store.write_if(store.read(), {"description": "from a fresh read"})
        assert manager().get(id=str(team_id)).description == "from a fresh read"


def test_a_manager_store_clears_a_column_written_as_none(
    server: Any, model_registry: Any
) -> None:
    """A done job clears its error with ``error=None`` through the app's
    update: None reaches the column, not "leave it"."""
    with _team_store(server, model_registry) as (manager, team_id, store):
        store.write({"description": "an earlier error"})
        store.write({"description": None})
        assert manager().get(id=str(team_id)).description is None
        assert store.write_if(store.read(), {"description": "set"})
        assert store.write_if(store.read(), {"description": None})
        assert manager().get(id=str(team_id)).description is None


def test_a_fresh_or_finished_job_is_not_stale():
    fresh = _stale_row()
    fresh.heartbeat_at = datetime.now(timezone.utc)
    assert not is_stale(fresh)
    finished = _stale_row()
    finished.state = DONE
    assert not is_stale(finished)


def test_a_job_alive_in_this_process_is_not_stale():
    release = threading.Event()
    thread = start_job("alive", lambda job: release.wait(5), lambda f: None)
    try:
        row = _stale_row()
        row.id = "alive"
        assert not is_stale(row)
    finally:
        release.set()
        thread.join(5)


def test_the_mixin_declares_the_row_fields():
    assert {"state", "done", "total", "step", "result", "error", "heartbeat_at"} <= set(
        BackgroundJobMixinModel.__annotations__
    )


def test_a_model_with_the_mixin_builds_its_columns():
    from sqlalchemy.orm import declarative_base

    from zephyrex.logic.AbstractLogicManager import ApplicationModel, ModelMeta
    from zephyrex.pydantic2.registry import ModelRegistry
    from zephyrex.pydantic2.sqlalchemy import create_sqlalchemy_model

    class JobProbeModel(
        ApplicationModel, BackgroundJobMixinModel.Optional, metaclass=ModelMeta
    ):
        name: str

    table = create_sqlalchemy_model(
        JobProbeModel, ModelRegistry(), base_model=declarative_base()
    ).__table__
    assert {"state", "done", "total", "step", "result", "error", "heartbeat_at"} <= set(
        table.columns.keys()
    )


def test_a_job_started_in_a_request_keeps_its_sessions_past_the_request():
    """The job runs under a copy of the request's context, which shared the
    request's session list: answering the request closed the job's sessions
    mid-work (RPG Wiki campaign start, fb98c3b)."""
    import asyncio
    from unittest.mock import MagicMock

    from zephyrex.database.RequestSessions import (
        RequestSessionScope,
        register_request_session,
    )

    session = MagicMock()
    session.in_transaction.return_value = True
    opened = threading.Event()
    finish = threading.Event()
    threads = []

    def work(job):
        register_request_session(session)  # what get_session() does
        opened.set()
        finish.wait(5)

    async def app(scope, receive, send):
        threads.append(start_job("in-request", work, lambda f: None))
        opened.wait(5)

    async def receive():
        return {"type": "http.request"}

    async def send(message):
        pass

    asyncio.run(RequestSessionScope(app)({"type": "http"}, receive, send))
    session.close.assert_not_called()
    finish.set()
    threads[0].join(5)
