# SPDX-License-Identifier: AGPL-3.0-or-later
"""Keep synchronous manager work off the event loop.

A worker serves every request on one event loop. A synchronous database,
HTTP or password-hashing call made on it holds every other request on that
worker until it returns. The routes the framework generates therefore await
a coroutine method on the loop and run any other method on a worker thread
(``starlette.concurrency.run_in_threadpool``, which carries the request's
context variables into the thread).
"""

import functools
import inspect
from typing import Any, Awaitable, Callable, ParamSpec, TypeVar

import anyio
from starlette.concurrency import run_in_threadpool

P = ParamSpec("P")
R = TypeVar("R")


def runs_on_loop(func: Callable[..., Any]) -> bool:
    """Whether ``func`` is a coroutine function, looking beneath a manager's
    hook wrapper (which keeps the authored method on ``_original_method``)."""
    return inspect.iscoroutinefunction(getattr(func, "_original_method", func))


async def call_off_loop(func: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Await a coroutine function; run any other callable on a worker thread.
    An awaitable a synchronous callable returns is awaited on the loop."""
    if runs_on_loop(func):
        result = func(*args, **kwargs)
    else:
        result = await run_in_threadpool(func, *args, **kwargs)
    if inspect.isawaitable(result):
        result = await result
    return result


async def keep_off_loop(func: Callable[P, R], *args: P.args, **kwargs: P.kwargs) -> R:
    """Run a synchronous ``func`` on a worker thread even when the request
    has just been given up. For the write that records what another service
    has already done (a payment taken, an account made there): on the loop it
    followed the answer at once, but waiting for a thread is a point where a
    client's disconnect would otherwise stop it, and the record be lost."""
    with anyio.CancelScope(shield=True):
        return await run_in_threadpool(func, *args, **kwargs)


def off_loop(func: Callable[P, R]) -> Callable[P, Awaitable[R]]:
    """A synchronous function as a coroutine function that runs it on a
    worker thread, the request's context variables carried. For a method
    callers ``await`` (an ability, by convention a coroutine) whose body
    only calls synchronous managers: write it as a plain ``def`` under
    ``@off_loop``, and it stays awaitable without holding the loop. The
    signature, name and docs are the function's (``__wrapped__``), so an
    ability catalogue reads them unchanged. Under ``@classmethod`` and
    ``@ability``, put ``@off_loop`` nearest the ``def``."""

    @functools.wraps(func)
    async def run(*args: P.args, **kwargs: P.kwargs) -> R:
        return await run_in_threadpool(func, *args, **kwargs)

    return run
