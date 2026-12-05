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

A task the request spawned (``asyncio.ensure_future``/``create_task``) copies
the request's context, so it registers into the same scope. Each session
remembers the task that opened it: one whose task is still running when the
request ends belongs to work that outlives the request (an rpg-ai turn that
answers 204 and runs on), so it is handed to that task and closed when the
task finishes, not mid-work. No ``detach_request_sessions()`` call is needed
in such a task.

A worker thread (``asyncio.to_thread``, ``run_in_threadpool``) has no task of
its own, so each task created inside a request scope carries its owner in its
context (a task factory the scope installs on the loop, chained to any
existing one), and the threads it starts copy that context: a session a
turn's ``to_thread`` read opens belongs to the turn too.
"""

from __future__ import annotations

import asyncio
import contextvars
import weakref
from typing import Any, List, Optional, Tuple

from zephyrex.lib.Logging import logger

# (session, the asyncio task that opened it, or None from a worker thread)
_Registered = Tuple[Any, Optional["asyncio.Task[Any]"]]

_request_sessions: contextvars.ContextVar[Optional[List[_Registered]]] = (
    contextvars.ContextVar("zephyrex_request_sessions", default=None)
)


# The task whose context this is, set by _owning_task_factory: a one-item
# holder, since the context is made before the task it belongs to.
_owner_task: contextvars.ContextVar[Optional[List[Any]]] = contextvars.ContextVar(
    "zephyrex_request_session_owner", default=None
)
_factory_loops: "weakref.WeakSet[asyncio.AbstractEventLoop]" = weakref.WeakSet()


def _current_task() -> Optional["asyncio.Task[Any]"]:
    try:
        return asyncio.current_task()
    except RuntimeError:  # a worker thread: its owner is in its context
        holder = _owner_task.get()
        return holder[0] if holder else None


def _install_owning_task_factory(loop: asyncio.AbstractEventLoop) -> None:
    """Make each task created inside a request scope record itself as the
    owner in its own context, so worker threads it starts know their task."""
    if loop in _factory_loops:
        return
    previous = loop.get_task_factory()

    def factory(loop: asyncio.AbstractEventLoop, coro: Any, **kwargs: Any) -> Any:
        context = kwargs.get("context")
        if context is None:
            context = contextvars.copy_context()
        if context.get(_request_sessions) is None:
            if previous is not None:
                return previous(loop, coro, **kwargs)
            return asyncio.Task(coro, loop=loop, **kwargs)
        holder: List[Any] = [None]
        context.run(_owner_task.set, holder)
        kwargs["context"] = context
        if previous is not None:
            task = previous(loop, coro, **kwargs)
        else:
            task = asyncio.Task(coro, loop=loop, **kwargs)
        holder[0] = task
        return task

    loop.set_task_factory(factory)
    _factory_loops.add(loop)


def register_request_session(session: Any) -> None:
    """Close ``session`` when the current request ends (no-op outside one).

    The scope holds one list that threadpool calls share (anyio copies the
    context, not the list), so a session opened in sync code is closed too."""
    sessions = _request_sessions.get()
    if sessions is not None:
        sessions.append((session, _current_task()))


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


def _close_when_done(task: "asyncio.Task[Any]", session: Any) -> None:
    """Close ``session`` (if still in a transaction) once ``task`` ends."""

    def _done(_: "asyncio.Future[Any]") -> None:
        if not _in_transaction(session):
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            close_sessions([session])
            return
        loop.run_in_executor(None, close_sessions, [session])

    task.add_done_callback(_done)


def split_outliving(
    registered: List[_Registered], request_task: Optional["asyncio.Task[Any]"]
) -> Tuple[List[Any], List[Tuple[Any, "asyncio.Task[Any]"]]]:
    """The request's own sessions, and those of tasks still running past it."""
    own: List[Any] = []
    outliving: List[Tuple[Any, "asyncio.Task[Any]"]] = []
    for session, task in registered:
        if task is not None and task is not request_task and not task.done():
            outliving.append((session, task))
        else:
            own.append(session)
    return own, outliving


def _in_transaction(session: Any) -> bool:
    try:
        return bool(session.in_transaction())
    except Exception:  # noqa: BLE001
        return False


class SessionScope:
    """A session scope: every session ``get_session()`` makes in its
    context is registered in it, and on exit the scope settles them. The
    sessions of tasks still running past it go to those tasks (closed when
    each finishes); its own that still hold a transaction are closed, or,
    with ``close=False``, left in ``left_open`` for the caller to close
    (the request middleware closes them off the loop). Entering it installs
    the owning-task factory on a running loop, so worker threads of tasks
    started inside it know their task.

    Use :func:`session_scope` for a job outside any request (a background
    worker): run it under a fresh ``contextvars.Context`` so it never joins
    a request's scope."""

    def __init__(self, close: bool = True) -> None:
        self.close = close
        self.registered: List[_Registered] = []
        self.left_open: List[Any] = []
        self._token: Optional["contextvars.Token[Optional[List[_Registered]]]"] = None

    def __enter__(self) -> "SessionScope":
        try:
            _install_owning_task_factory(asyncio.get_running_loop())
        except RuntimeError:  # no loop: a plain thread
            pass
        self._token = _request_sessions.set(self.registered)
        return self

    def __exit__(self, *exc: Any) -> None:
        if self._token is not None:
            _request_sessions.reset(self._token)
            self._token = None
        sessions, outliving = split_outliving(self.registered, _current_task())
        for session, task in outliving:
            _close_when_done(task, session)
        # A session with no transaction holds no connection (most were
        # closed by the manager that opened them): only the rest are closed.
        self.left_open = [s for s in sessions if _in_transaction(s)]
        if self.close and self.left_open:
            close_sessions(self.left_open)
            logger.debug(
                f"Closed {len(self.left_open)} database session(s) a job left "
                "in a transaction"
            )


def session_scope() -> SessionScope:
    """A scope that closes, on exit, the sessions its context left in a
    transaction: for a job outside any request (see :class:`SessionScope`)."""
    return SessionScope(close=True)


class RequestSessionScope:
    """ASGI middleware: see the module doc."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        # The request's sessions are closed off the loop (a rollback is a
        # round trip), so the scope leaves them to this middleware.
        request_scope = SessionScope(close=False)
        try:
            with request_scope:
                await self.app(scope, receive, send)
        finally:
            if request_scope.left_open:
                from starlette.concurrency import run_in_threadpool

                await run_in_threadpool(close_sessions, request_scope.left_open)
                logger.debug(
                    f"Closed {len(request_scope.left_open)} database session(s) "
                    f"{scope.get('path')} left in a transaction"
                )
