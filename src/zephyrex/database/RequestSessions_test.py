# SPDX-License-Identifier: AGPL-3.0-or-later
"""A raw session a request opened is closed when the request ends: one left
open held its pooled connection idle in a transaction for 49 minutes (rpg-ai
dev lore search, 2026-12-04)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from zephyrex.database.RequestSessions import (
    RequestSessionScope,
    register_request_session,
    session_scope,
)
from zephyrex.logic.AbstractLogicManager import AbstractBLLManager


def _serve(app, scope_type: str = "http") -> None:
    async def receive():
        return {"type": "http.request"}

    async def send(message):
        pass

    asyncio.run(RequestSessionScope(app)({"type": scope_type}, receive, send))


def test_a_session_left_open_in_a_request_is_closed_at_its_end():
    engine = create_engine("sqlite://")
    opened: list[Session] = []

    async def app(scope, receive, send):
        def sync_endpoint() -> None:
            # Sync code runs in the threadpool, as a manager's does.
            session = Session(engine)
            register_request_session(session)
            session.execute(text("select 1"))  # begins a transaction
            opened.append(session)

        await run_in_threadpool(sync_endpoint)
        assert opened[0].in_transaction()

    _serve(app)

    assert not opened[0].in_transaction()


def test_outside_a_request_nothing_is_registered():
    session = MagicMock()
    register_request_session(session)

    async def app(scope, receive, send):
        pass

    _serve(app, scope_type="lifespan")
    session.close.assert_not_called()


def _manager(sessions: list) -> object:
    def make() -> MagicMock:
        session = MagicMock()
        sessions.append(session)
        return session

    probe = type("ProbeManager", (), {})()
    probe.model_registry = SimpleNamespace(
        DB=SimpleNamespace(session=make, manager=None)
    )
    return probe


def test_manager_db_is_one_session_until_closed():
    sessions: list = []
    manager = _manager(sessions)
    db = AbstractBLLManager.db.fget

    first = db(manager)
    assert db(manager) is first  # add() then commit() hit one transaction

    AbstractBLLManager.close_db(manager)
    first.close.assert_called_once()
    assert db(manager) is not first


def test_a_streamed_body_keeps_its_sessions_until_it_is_sent():
    """A StreamingResponse keeps working after its endpoint returns (rpg-ai's
    turns): the scope closes sessions only once the whole body is sent, never
    while the stream still uses them."""
    from fastapi import FastAPI
    from fastapi.responses import StreamingResponse
    from fastapi.testclient import TestClient

    from zephyrex.database.RequestSessions import RequestSessionScope

    engine = create_engine("sqlite://")
    states: list[bool] = []
    opened: list[Session] = []
    app = FastAPI()
    app.add_middleware(RequestSessionScope)

    @app.get("/turn")
    def turn():
        def body():
            session = Session(engine)
            register_request_session(session)
            session.execute(text("select 1"))
            opened.append(session)
            for chunk in ("a", "b", "c"):
                states.append(session.in_transaction())
                yield chunk

        return StreamingResponse(body())

    with TestClient(app) as client:
        assert client.get("/turn").text == "abc"

    assert states == [True, True, True]  # open through every chunk
    assert not opened[0].in_transaction()  # closed once the body was sent


def test_a_task_that_outlives_its_request_keeps_its_sessions():
    """rpg-ai answers 204 and runs the turn in ensure_future(body()): the task
    copies the request's context, so the request's end closed the turn's
    sessions mid-work ("cannot be converted to 'persistent' state"). Its
    sessions are now closed when the task ends, with no detach call."""
    engine = create_engine("sqlite://")
    seen: dict = {}

    async def main() -> None:
        go_on = asyncio.Event()
        opened = asyncio.Event()
        own = Session(engine)

        async def turn() -> None:
            session = Session(engine)
            register_request_session(session)
            session.execute(text("select 1"))
            seen["turn"] = session
            opened.set()
            await go_on.wait()
            seen["open_after_request"] = session.in_transaction()

        async def app(scope, receive, send):
            register_request_session(own)  # the request's own session
            own.execute(text("select 1"))
            seen["task"] = asyncio.ensure_future(turn())
            await opened.wait()

        async def receive():
            return {"type": "http.request"}

        async def send(message):
            pass

        await RequestSessionScope(app)({"type": "http"}, receive, send)
        seen["own_closed"] = not own.in_transaction()
        go_on.set()
        await seen["task"]
        for _ in range(50):  # the close runs off the loop
            if not seen["turn"].in_transaction():
                break
            await asyncio.sleep(0.02)

    asyncio.run(main())

    assert seen["own_closed"]
    assert seen["open_after_request"]  # untouched while the turn ran
    assert not seen["turn"].in_transaction()  # closed when the turn ended


def test_a_worker_thread_of_an_outliving_task_is_its_task_s():
    """rpg-ai's turns read through asyncio.to_thread: the thread has no task of
    its own, so its sessions were closed at the request's end. The thread
    copies its task's context, which names the task as their owner."""
    engine = create_engine("sqlite://")
    seen: dict = {}

    async def main() -> None:
        go_on = asyncio.Event()
        opened = asyncio.Event()
        own: list = []

        def read() -> Session:
            session = Session(engine)
            register_request_session(session)
            session.execute(text("select 1"))
            return session

        async def turn() -> None:
            seen["turn"] = await asyncio.to_thread(read)
            opened.set()
            await go_on.wait()
            seen["open_after_request"] = seen["turn"].in_transaction()

        async def app(scope, receive, send):
            own.append(await run_in_threadpool(read))  # the request's own
            seen["task"] = asyncio.ensure_future(turn())
            await opened.wait()

        async def receive():
            return {"type": "http.request"}

        async def send(message):
            pass

        await RequestSessionScope(app)({"type": "http"}, receive, send)
        seen["own_closed"] = not own[0].in_transaction()
        go_on.set()
        await seen["task"]
        for _ in range(50):
            if not seen["turn"].in_transaction():
                break
            await asyncio.sleep(0.02)

    asyncio.run(main())

    assert seen["own_closed"]
    assert seen["open_after_request"]
    assert not seen["turn"].in_transaction()


def _open_session(engine) -> Session:
    session = Session(engine)
    register_request_session(session)
    session.execute(text("select 1"))  # begins a transaction
    return session


def test_a_job_scope_closes_a_session_it_left_in_a_transaction():
    engine = create_engine("sqlite://")
    with session_scope():
        session = _open_session(engine)
        assert session.in_transaction()
    assert not session.in_transaction()


def test_nested_scopes_do_not_close_each_other_s_sessions():
    engine = create_engine("sqlite://")
    with session_scope():
        outer = _open_session(engine)
        with session_scope():
            inner = _open_session(engine)
        assert not inner.in_transaction()
        assert outer.in_transaction()  # the inner scope left it alone
    assert not outer.in_transaction()


def test_a_fresh_context_never_joins_a_request_s_scope():
    import contextvars

    engine = create_engine("sqlite://")
    detached: list[Session] = []

    async def app(scope, receive, send):
        detached.append(contextvars.Context().run(_open_session, engine))

    _serve(app)

    # The request's end did not close it: it was never in the request's list.
    assert detached[0].in_transaction()
    detached[0].close()


def test_a_request_that_raises_still_closes_its_sessions():
    import pytest

    engine = create_engine("sqlite://")
    opened: list[Session] = []

    async def app(scope, receive, send):
        opened.append(_open_session(engine))
        raise RuntimeError("the endpoint failed")

    with pytest.raises(RuntimeError):
        _serve(app)
    assert not opened[0].in_transaction()


def test_a_job_scope_in_a_task_closes_on_its_loop():
    engine = create_engine("sqlite://")
    opened: list[Session] = []

    async def job() -> None:
        with session_scope():
            opened.append(_open_session(engine))
            await asyncio.sleep(0)

    asyncio.run(job())
    assert not opened[0].in_transaction()
