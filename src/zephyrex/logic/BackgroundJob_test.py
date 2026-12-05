# SPDX-License-Identifier: AGPL-3.0-or-later
"""A background job reports on its row, beats while it runs, records its
result or error, and a dead one is failed and undone (zephyrex-rpg-wiki's
campaign start, 2026-12-04)."""

import threading
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Dict, List

from zephyrex.logic.BackgroundJob import (
    DONE,
    FAILED,
    FAILED_MESSAGE,
    RUNNING,
    BackgroundJobMixinModel,
    JobError,
    check_stale,
    is_stale,
    start_job,
)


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
    row = _stale_row()
    writes: List[Dict[str, Any]] = []

    def undo(_row: Any) -> str:
        raise RuntimeError(_INTERNAL)

    assert check_stale(row, writes.append, undo)
    _without_detail(writes[-1]["error"])
    assert "undoing it failed" in writes[-1]["error"]


def test_a_failed_undo_with_a_job_error_says_why():
    row = _stale_row()
    writes: List[Dict[str, Any]] = []

    def undo(_row: Any) -> str:
        raise JobError("the copy's files were already gone")

    assert check_stale(row, writes.append, undo)
    assert writes[-1]["error"].endswith(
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


def test_a_dead_job_is_failed_and_undone():
    row = _stale_row()
    writes: List[Dict[str, Any]] = []
    undone = []

    assert check_stale(
        row,
        writes.append,
        lambda r: undone.append(r.id) or "the partial copy was undone",
    )
    assert undone == ["dead"]
    assert writes[0]["state"] == FAILED
    assert "stopped at copy (3 of 9)" in writes[0]["error"]
    assert writes[-1]["error"].endswith("; the partial copy was undone")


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
