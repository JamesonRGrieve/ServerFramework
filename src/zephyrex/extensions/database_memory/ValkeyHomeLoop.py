# SPDX-License-Identifier: AGPL-3.0-or-later
"""Keep the async Valkey client on the event loop that owns it.

``redis.asyncio`` connections belong to the loop they were opened on. The
framework's sync code (BLL managers, now run on the request threadpool, and
the sync rate-limit / replay APIs) reaches the Valkey backends through
``_cache_sync_run``, which drives each coroutine on a fresh, short-lived loop.
Using the shared client there puts its pooled connections on a loop that is
closed a moment later, and the next caller on another loop gets them back.

``on_home_loop`` routes a backend's async method to the client's own loop:

- already on that loop: run it directly;
- on another loop while the home loop is free: hand it to the home loop and
  wait for the answer;
- on a loop bridged from the home loop's own thread (that thread is blocked
  waiting for us, so it cannot run anything): use a one-off client on the
  current loop and close it afterwards.

With no home loop recorded (a CLI, a test) the method runs as before.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import copy
import functools
import logging
from contextlib import asynccontextmanager
from typing import (
    Any,
    AsyncIterator,
    Awaitable,
    Callable,
    Coroutine,
    Optional,
    TypeVar,
)

_logger = logging.getLogger(__name__)

_home_loop: Optional[asyncio.AbstractEventLoop] = None

R = TypeVar("R")


def set_home_loop(loop: Optional[asyncio.AbstractEventLoop]) -> None:
    """Record the loop that owns the shared Valkey client (None clears it)."""
    global _home_loop
    _home_loop = loop


def get_home_loop() -> Optional[asyncio.AbstractEventLoop]:
    """The loop that owns the shared Valkey client, or None."""
    return _home_loop


def _one_off_client(client: Any) -> Any:
    """A new client with the shared one's connection settings, or None when
    the shared client is not a real ``redis.asyncio`` client."""
    pool = getattr(client, "connection_pool", None)
    kwargs = getattr(pool, "connection_kwargs", None)
    if pool is None or not isinstance(kwargs, dict):
        return None
    try:
        pool_copy = type(pool)(connection_class=pool.connection_class, **kwargs)
        return type(client)(connection_pool=pool_copy)
    except Exception as exc:  # noqa: BLE001
        _logger.debug("Valkey one-off client unavailable: %s", exc)
        return None


async def _close(client: Any) -> None:
    """Close a one-off client and its pool's connections on the running loop.

    A client handed its own pool never closes that pool (redis-py: "If a pool
    is passed in, do not close it"), so a plain ``aclose()`` only returned the
    connection to the pool and the socket stayed open until collected, after
    its loop had closed ("Event loop is closed" in StreamWriter.__del__,
    rpg-ai dev at cb76a343, 2026-12-15)."""
    try:
        closer = getattr(client, "aclose", None) or client.close
        await closer(close_connection_pool=True)
    except Exception as exc:  # noqa: BLE001
        _logger.debug("Valkey one-off client close failed: %s", exc)


@asynccontextmanager
async def client_here(client: Any) -> AsyncIterator[Any]:
    """The client to use on the running loop: the shared one on its home loop
    (or with no home recorded), elsewhere a one-off client with its settings,
    closed before this loop ends. A pooled connection opened on a passing loop
    would outlive it and fail when collected ("Event loop is closed")."""
    home = _home_loop
    if home is None or home is asyncio.get_running_loop() or home.is_closed():
        yield client
        return
    one_off = _one_off_client(client)
    if one_off is None:
        yield client
        return
    try:
        yield one_off
    finally:
        await _close(one_off)


def on_home_loop(
    method: Callable[..., Coroutine[Any, Any, R]],
) -> Callable[..., Awaitable[R]]:
    """Decorate an async method of an object holding the client in ``_client``."""

    @functools.wraps(method)
    async def wrapper(self: Any, *args: Any, **kwargs: Any) -> R:
        from zephyrex.logic.AbstractLogicManager import bridged_from_loop

        home = _home_loop
        current = asyncio.get_running_loop()
        if home is None or home is current or home.is_closed() or not home.is_running():
            return await method(self, *args, **kwargs)
        if bridged_from_loop() is not home:
            future: "concurrent.futures.Future[R]" = asyncio.run_coroutine_threadsafe(
                method(self, *args, **kwargs), home
            )
            return await asyncio.wrap_future(future)
        client = _one_off_client(self._client)
        if client is None:
            return await method(self, *args, **kwargs)
        clone = copy.copy(self)
        clone._client = client
        try:
            return await method(clone, *args, **kwargs)
        finally:
            await _close(client)

    return wrapper
