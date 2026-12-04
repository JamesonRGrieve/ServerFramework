# SPDX-License-Identifier: AGPL-3.0-or-later
"""Close every raw session a request opened when the request ends.

``DatabaseManager.get_session()`` (what ``manager.db`` returns) hands out a
session the caller must close. One that is not closed keeps its pooled
connection, and with it any transaction its first statement began: a lore
search that ran ``manager.db.execute(text(...))`` and never committed or
closed held connections "idle in transaction" for 49 minutes, which blocked
``CREATE INDEX CONCURRENTLY`` (rpg-ai dev, 2026-12-04). Sessions sit in
reference cycles, so only the cyclic garbage collector, whenever it runs,
would have returned them.

``RequestSessionScope`` (ASGI middleware) opens a scope for each HTTP
request; ``get_session()`` registers each session it makes in the scope, and
the scope closes them all when the request (and its background tasks) is
done. Closing rolls back what was not committed and returns the connection.
Sessions a ``with``-block already closed are untouched; outside a request
nothing is registered.
"""

from __future__ import annotations

import contextvars
from typing import Any, List, Optional

from zephyrex.lib.Logging import logger

_request_sessions: contextvars.ContextVar[Optional[List[Any]]] = contextvars.ContextVar(
    "zephyrex_request_sessions", default=None
)


def register_request_session(session: Any) -> None:
    """Close ``session`` when the current request ends (no-op outside one).

    The scope holds one list that threadpool calls share (anyio copies the
    context, not the list), so a session opened in sync code is closed too."""
    sessions = _request_sessions.get()
    if sessions is not None:
        sessions.append(session)


def detach_request_sessions() -> None:
    """Take the current context out of the request's session scope.

    For a thread that outlives the request it was started from (a
    background job under ``contextvars.copy_context()``): the copied context
    shares the request's list, so without this every session the thread
    opened would be closed when the request answered, mid-work (an RPG Wiki
    campaign start failed with "this identity map is no longer valid").
    Its sessions then end with their managers instead."""
    _request_sessions.set(None)


def close_sessions(sessions: List[Any]) -> int:
    """Close each session; the number that still held a transaction."""
    left_open = 0
    for session in sessions:
        try:
            if session.in_transaction():
                left_open += 1
            session.close()
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Closing a request's database session failed: {exc}")
    return left_open


def _in_transaction(session: Any) -> bool:
    try:
        return bool(session.in_transaction())
    except Exception:  # noqa: BLE001
        return False


class RequestSessionScope:
    """ASGI middleware: see the module doc."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        sessions: List[Any] = []
        token = _request_sessions.set(sessions)
        try:
            await self.app(scope, receive, send)
        finally:
            _request_sessions.reset(token)
            # A session with no transaction holds no connection (most were
            # closed by the manager that opened them): only the rest are
            # closed, off the loop, since a rollback is a round trip.
            left_open = [session for session in sessions if _in_transaction(session)]
            if left_open:
                from starlette.concurrency import run_in_threadpool

                await run_in_threadpool(close_sessions, left_open)
                logger.debug(
                    f"Closed {len(left_open)} database session(s) {scope.get('path')} "
                    "left in a transaction"
                )
