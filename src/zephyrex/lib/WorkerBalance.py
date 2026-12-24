# SPDX-License-Identifier: AGPL-3.0-or-later
"""Keep a busy worker from holding the kept-alive connections it accepted.

uvicorn's workers accept from one shared socket, and a connection stays with
the worker that accepted it for as long as the client keeps it alive. A
proxy in front (Next.js, nginx) keeps a pool of such connections and reuses
the most recently freed one first, so its requests pile onto whichever
workers hold the busiest connections: on one deployment one worker sat at a
full core (the most one Python process does) while others idled.

Here a worker that is busy, its event loop answering late, ends each HTTP
response with ``Connection: close``. The proxy opens a new connection for
its next request, and the shared socket hands it to whichever worker
accepts first: one with room, since a busy one is slow to get to its accept.
An idle worker keeps its connections. Load follows room, not history.

Busy is the event loop answering a short sleep late by
``WORKER_SHED_LAG_MS`` (default 100) or more, at any moment in the last
second: Python work holding the loop or the GIL, whether on the loop or in
the worker's threads. 0 turns it off; so does a single worker, which has no
one to hand a connection to. A websocket (a live room) cannot move once
open; new ones go, like new connections, to a worker with room.
"""

import asyncio
import time
from collections import deque
from typing import Deque, Optional, Tuple

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from zephyrex.lib.Environment import env
from zephyrex.lib.Logging import logger

LAG_DEFAULT_MS = 100.0
SAMPLE_SECONDS = 0.05
WINDOW_SECONDS = 1.0


def _workers() -> int:
    raw = (env("UVICORN_WORKERS") or "").strip()
    return int(raw) if raw.isdigit() else 1


def _lag_seconds() -> float:
    raw = (env("WORKER_SHED_LAG_MS") or "").strip()
    if not raw:
        return LAG_DEFAULT_MS / 1000
    try:
        milliseconds = float(raw)
    except ValueError:
        logger.warning(
            "WORKER_SHED_LAG_MS=%r is not a number; using %s",
            raw,
            LAG_DEFAULT_MS,
        )
        milliseconds = LAG_DEFAULT_MS
    return max(0.0, milliseconds) / 1000


class LoopLag:
    """How late this worker's event loop has answered lately: a task sleeps
    ``SAMPLE_SECONDS`` at a time and records how much longer it took."""

    def __init__(self) -> None:
        self.samples: Deque[Tuple[float, float]] = deque()
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._task: Optional["asyncio.Task[None]"] = None

    def ensure_running(self) -> None:
        loop = asyncio.get_running_loop()
        if self._loop is loop and self._task is not None and not self._task.done():
            return
        self._loop = loop
        self.samples.clear()
        self._task = loop.create_task(self._sample(loop))

    async def _sample(self, loop: asyncio.AbstractEventLoop) -> None:
        while True:
            started = loop.time()
            await asyncio.sleep(SAMPLE_SECONDS)
            self.note(max(0.0, loop.time() - started - SAMPLE_SECONDS))

    def note(self, lag: float, now: Optional[float] = None) -> None:
        moment = time.monotonic() if now is None else now
        self.samples.append((moment, lag))
        while self.samples and self.samples[0][0] < moment - WINDOW_SECONDS:
            self.samples.popleft()

    def recent(self, now: Optional[float] = None) -> float:
        """The longest lag in the last ``WINDOW_SECONDS``."""
        moment = time.monotonic() if now is None else now
        return max(
            (lag for at, lag in self.samples if at >= moment - WINDOW_SECONDS),
            default=0.0,
        )


class WorkerBalanceMiddleware:
    """ASGI middleware: see the module doc."""

    def __init__(
        self,
        app: ASGIApp,
        lag_seconds: Optional[float] = None,
        workers: Optional[int] = None,
    ) -> None:
        self.app = app
        self.lag_seconds = _lag_seconds() if lag_seconds is None else lag_seconds
        self.enabled = self.lag_seconds > 0 and (
            (_workers() if workers is None else workers) > 1
        )
        self.lag = LoopLag()
        self.shed = 0

    def busy(self) -> bool:
        return self.lag.recent() >= self.lag_seconds

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if not self.enabled or scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        self.lag.ensure_running()

        async def send_closing_when_busy(message: Message) -> None:
            if message["type"] == "http.response.start" and self.busy():
                headers = [
                    (name, value)
                    for name, value in message.get("headers") or []
                    if name.lower() != b"connection"
                ]
                headers.append((b"connection", b"close"))
                message = {**message, "headers": headers}
                self.shed += 1
            await send(message)

        await self.app(scope, receive, send_closing_when_busy)
