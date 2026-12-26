# SPDX-License-Identifier: AGPL-3.0-or-later
"""A busy worker lets go of its kept-alive connections, so requests reach
workers with room.

Before this, one kept-alive connection stayed with the worker that accepted
it: a proxy reusing its connections piled requests onto a few workers (one
at a full core, others idle). The end-to-end check runs real uvicorn
workers and one kept-alive client sending CPU-heavy requests: without the
middleware every request lands on one worker, with it they spread."""

import asyncio
import collections
import os
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Iterator, List, Set, Tuple

import httpx
import pytest
from starlette.types import Message

import zephyrex
from zephyrex.lib.WorkerBalance import (
    LAG_DEFAULT_MS,
    WINDOW_SECONDS,
    LoopLag,
    WorkerBalanceMiddleware,
)

WORKERS = 4
REQUESTS = 80
BUSY_THREADS = 28
CLIENTS = 8


# -- the lag window -----------------------------------------------------------


def test_the_lag_is_the_longest_in_the_last_window():
    lag = LoopLag()
    lag.note(0.3, now=100.0)
    lag.note(0.01, now=100.5)
    assert lag.recent(now=100.6) == 0.3
    assert lag.recent(now=100.0 + WINDOW_SECONDS + 0.2) == 0.01
    assert lag.recent(now=200.0) == 0.0


def _burn(seconds: float) -> None:
    until = time.perf_counter() + seconds
    while time.perf_counter() < until:
        pass


def test_python_work_in_the_worker_threads_makes_the_loop_late():
    """Sync routes run in the worker's thread pool, not on the loop: their
    Python work still holds the GIL the loop needs, so the loop answers
    late. With as many busy threads as one deployment had (28) the worst lag
    is many times the idle loop's, and tens of milliseconds.

    How late depends on the machine: on a quiet one it passes the 100 ms
    default (``LAG_DEFAULT_MS``, set from the deployment's measurement), but
    a full shard on a loaded runner read 60 to 70 ms over the whole burn
    (zxs-full-55, 56, 58), so the default is not what this test holds."""

    class _Worst(LoopLag):
        """A LoopLag that also keeps the worst lag it ever noted (its own
        samples hold only the last window)."""

        worst = 0.0

        def note(self, lag: float, now: Any = None) -> None:
            self.worst = max(self.worst, lag)
            super().note(lag, now)

    async def measure(busy: int) -> float:
        lag = _Worst()
        lag.ensure_running()
        loop = asyncio.get_running_loop()
        if busy:
            await asyncio.gather(
                *(loop.run_in_executor(pool, _burn, 1.0) for _ in range(busy))
            )
        else:
            await asyncio.sleep(1.0)
        worst: float = lag.worst
        return worst

    with ThreadPoolExecutor(max_workers=BUSY_THREADS) as pool:
        idle = asyncio.run(measure(0))
        busy = asyncio.run(measure(BUSY_THREADS))
    assert busy >= 0.025, (idle, busy)
    assert busy >= 3 * idle, (idle, busy)
    assert LAG_DEFAULT_MS == 100.0


# -- the middleware -----------------------------------------------------------


async def _ok(scope: Any, receive: Any, send: Any) -> None:
    await send(
        {
            "type": "http.response.start",
            "status": 200,
            "headers": [(b"connection", b"keep-alive"), (b"x-a", b"1")],
        }
    )
    await send({"type": "http.response.body", "body": b"ok"})


def _headers_sent(middleware: WorkerBalanceMiddleware, kind: str = "http") -> Any:
    sent: List[Message] = []

    async def receive() -> Message:
        return {"type": "http.request"}

    async def send(message: Message) -> None:
        sent.append(message)

    asyncio.run(middleware({"type": kind}, receive, send))
    return sent[0].get("headers") if sent else None


def test_a_busy_worker_closes_the_connection_after_the_response():
    middleware = WorkerBalanceMiddleware(_ok, lag_seconds=0.1, workers=4)
    middleware.lag.note(0.25)
    headers = _headers_sent(middleware)
    assert (b"connection", b"close") in headers
    assert (b"connection", b"keep-alive") not in headers
    assert (b"x-a", b"1") in headers
    assert middleware.shed == 1


def test_a_worker_with_room_keeps_it():
    middleware = WorkerBalanceMiddleware(_ok, lag_seconds=0.1, workers=4)
    middleware.lag.note(0.02)
    assert (b"connection", b"close") not in _headers_sent(middleware)
    assert middleware.shed == 0


def test_one_worker_or_a_zero_threshold_turns_it_off():
    for middleware in (
        WorkerBalanceMiddleware(_ok, lag_seconds=0.1, workers=1),
        WorkerBalanceMiddleware(_ok, lag_seconds=0.0, workers=4),
    ):
        assert not middleware.enabled
        middleware.lag.note(5.0)
        assert (b"connection", b"close") not in _headers_sent(middleware)


# -- real workers -------------------------------------------------------------


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port: int = probe.getsockname()[1]
        return port


@pytest.fixture
def serve() -> Iterator[Any]:
    started: List["subprocess.Popen[bytes]"] = []

    def start(shed_lag_ms: str) -> str:
        port = _free_port()
        source = str(Path(zephyrex.__file__).resolve().parent.parent)
        environment = {
            **os.environ,
            "PYTHONPATH": os.pathsep.join(
                [source, *filter(None, [os.environ.get("PYTHONPATH")])]
            ),
            "UVICORN_WORKERS": str(WORKERS),
            "WORKER_SHED_LAG_MS": shed_lag_ms,
        }
        started.append(
            subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "uvicorn",
                    "zephyrex.testing.worker_spread_app:app",
                    "--factory",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(port),
                    "--workers",
                    str(WORKERS),
                    "--lifespan",
                    "off",
                    "--log-level",
                    "warning",
                ],
                env=environment,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        )
        base = f"http://127.0.0.1:{port}"
        _wait_for_every_worker(base)
        return base

    yield start
    for process in started:
        process.terminate()
        try:
            process.wait(timeout=30)
        except subprocess.TimeoutExpired:
            process.kill()


def _wait_for_every_worker(base: str) -> None:
    """Until each worker has answered a new connection: one still starting
    takes nothing, which would skew the count."""
    seen: Set[str] = set()
    deadline = time.monotonic() + 120
    while len(seen) < WORKERS:
        assert time.monotonic() < deadline, f"only {len(seen)} workers started"
        try:
            answered = httpx.get(base + "/", headers={"Connection": "close"})
            seen.add(answered.text)
        except httpx.TransportError:
            time.sleep(0.2)


def _who_answers(base: str) -> Tuple[collections.Counter, int]:
    """Which worker answers each of REQUESTS CPU-heavy requests sent one
    after another over one kept-alive client, and how many of the answers
    closed the connection."""
    answered: collections.Counter = collections.Counter()
    closed = 0
    with httpx.Client(limits=httpx.Limits(max_connections=1)) as client:
        for _ in range(REQUESTS):
            response = client.get(base + "/burn")
            answered[response.text] += 1
            if response.headers.get("connection", "").lower() == "close":
                closed += 1
    return answered, closed


def test_a_busy_worker_lets_go_of_a_kept_alive_connection(serve):
    """Without shedding one kept-alive client stays on one worker; with it,
    the busy worker closes the connection after its answers.

    Which worker accepts the client's next connection is the kernel's
    choice, and with one client every other worker is idle, so this test
    does not count the spread: under uvloop the worker that just answered
    is often first back to its accept, and is free by then. Load from
    several clients at once, where the spread matters, is the next test.
    """
    sticky, sticky_closed = _who_answers(serve("0"))
    assert max(sticky.values()) == REQUESTS, sticky
    assert sticky_closed == 0, sticky_closed
    shed, shed_closed = _who_answers(serve("20"))
    assert shed_closed >= REQUESTS // 2, (shed_closed, shed)


def test_clients_reconnecting_together_still_spread(serve):
    """Several kept-alive clients at once: when busy workers let go of
    their connections together, the new ones do not all land on one."""
    base = serve("20")
    answered: collections.Counter = collections.Counter()
    counting = threading.Lock()

    def client() -> None:
        with httpx.Client(limits=httpx.Limits(max_connections=1)) as session:
            for _ in range(REQUESTS // CLIENTS * 2):
                worker = session.get(base + "/burn").text
                with counting:
                    answered[worker] += 1

    with ThreadPoolExecutor(max_workers=CLIENTS) as clients:
        for done in [clients.submit(client) for _ in range(CLIENTS)]:
            done.result()
    total = sum(answered.values())
    assert len(answered) == WORKERS, answered
    assert max(answered.values()) <= total * 0.5, answered
