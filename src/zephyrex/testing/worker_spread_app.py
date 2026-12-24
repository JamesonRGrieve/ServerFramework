# SPDX-License-Identifier: AGPL-3.0-or-later
"""A tiny ASGI app for ``zephyrex.lib.WorkerBalance_test``, served by real
uvicorn workers: every response says which worker (process id) answered,
and ``/burn`` holds the worker's event loop with Python work for
``BURN_SECONDS``, as a CPU-heavy request does."""

import os
import time

from starlette.types import Receive, Scope, Send

from zephyrex.lib.WorkerBalance import WorkerBalanceMiddleware

BURN_SECONDS = 0.04


async def _answer(scope: Scope, receive: Receive, send: Send) -> None:
    if scope["type"] != "http":
        return
    if scope["path"] == "/burn":
        until = time.perf_counter() + BURN_SECONDS
        while time.perf_counter() < until:
            pass
    body = str(os.getpid()).encode()
    await send(
        {
            "type": "http.response.start",
            "status": 200,
            "headers": [
                (b"content-type", b"text/plain"),
                (b"content-length", str(len(body)).encode()),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


def app() -> WorkerBalanceMiddleware:
    """The factory uvicorn runs in each worker."""
    return WorkerBalanceMiddleware(_answer)
