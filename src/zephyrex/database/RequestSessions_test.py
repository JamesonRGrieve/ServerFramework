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
    db = AbstractBLLManager.db.fget  # type: ignore[attr-defined]

    first = db(manager)
    assert db(manager) is first  # add() then commit() hit one transaction

    AbstractBLLManager.close_db(manager)  # type: ignore[arg-type]
    first.close.assert_called_once()
    assert db(manager) is not first
