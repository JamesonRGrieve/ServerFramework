# SPDX-License-Identifier: AGPL-3.0-or-later
"""Detached streams: a run goes on whatever happens to its followers, its
frames are kept in order for any follower, stop is its own call, and one run
at a time per owner and key. In process, and across two "workers" sharing a
real Valkey (``ZEPHYREX_TEST_VALKEY_SERVER``; skipped where none is set)."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Callable
from typing import Any, List, Optional
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

import zephyrex.extensions.database_memory.ValkeyHomeLoop as home_loop
import zephyrex.lib.DetachedStreams as detached
from zephyrex.database.RequestSessions import (
    RequestSessionScope,
    register_request_session,
)
from zephyrex.extensions.database_memory.ValkeyBroadcast_test import (
    VALKEY_SERVER,
    valkey_url,  # noqa: F401 - the fixture, used by name
)
from zephyrex.extensions.database_memory.EXT_DatabaseMemory_wiring_test import (
    _restore_framework_backend_globals,  # noqa: F401 - autouse: wiring leaves no backends behind
)
from zephyrex.lib.DetachedStreams import DetachedStreams, DetachedStreamLost

HEARTBEAT = ": hb\n\n"
QUICK = 0.05
WAIT_SECONDS = 5.0


@pytest.fixture(autouse=True)
def _in_process(monkeypatch: pytest.MonkeyPatch) -> None:
    """No Valkey client or home loop left by another test."""
    monkeypatch.setattr(detached, "_client", None)
    monkeypatch.setattr(home_loop, "_home_loop", None)


def _streams(**overrides: Any) -> DetachedStreams:
    options: dict[str, Any] = {
        "heartbeat": HEARTBEAT,
        "heartbeat_seconds": QUICK,
        "on_error": lambda error: f"error:{type(error).__name__}",
        "on_stop": "stopped",
    }
    options.update(overrides)
    return DetachedStreams("test.runs", **options)


def _frames(
    *pieces: str, gate: Optional[asyncio.Event] = None
) -> Callable[[], AsyncIterator[str]]:
    """A run yielding ``pieces``, waiting on ``gate`` (when given) before the last."""

    async def run() -> AsyncIterator[str]:
        for index, piece in enumerate(pieces):
            if gate is not None and index == len(pieces) - 1:
                await gate.wait()
            yield piece

    return run


async def _collect(
    stream: AsyncIterator[str], keep_heartbeats: bool = False
) -> List[str]:
    return [frame async for frame in stream if keep_heartbeats or frame != HEARTBEAT]


async def _done(streams: DetachedStreams, key: str, owner: str) -> None:
    deadline = time.monotonic() + WAIT_SECONDS
    while True:
        state = await streams.now(key, owner)
        if state is not None and state.done:
            return
        assert time.monotonic() < deadline, "the run did not finish"
        await asyncio.sleep(QUICK)


# ---- in process -------------------------------------------------------------------------


async def test_frames_are_kept_in_order_and_replayed_from_any_index() -> None:
    streams = _streams()
    run_id = await streams.begin("chat", "ann", _frames("a", HEARTBEAT, "b", "c"))
    assert run_id
    await _done(streams, "chat", "ann")
    assert await _collect(streams.follow("chat", "ann")) == ["a", "b", "c"]
    assert await _collect(streams.follow("chat", "ann", 2)) == ["c"]
    state = await streams.now("chat", "ann")
    assert state is not None and (state.id, state.done, state.count) == (
        run_id,
        True,
        3,
    )


async def test_a_follower_follows_live_with_a_heartbeat_in_pauses() -> None:
    streams = _streams()
    gate = asyncio.Event()
    await streams.begin("chat", "ann", _frames("a", "b", gate=gate))
    seen: List[str] = []

    async def follow() -> None:
        async for frame in streams.follow("chat", "ann"):
            seen.append(frame)
            if frame == HEARTBEAT:
                gate.set()

    await asyncio.wait_for(follow(), WAIT_SECONDS)
    assert seen[0] == "a" and seen[-1] == "b" and HEARTBEAT in seen


async def test_dropping_a_follower_does_not_touch_the_run() -> None:
    streams = _streams()
    gate = asyncio.Event()
    await streams.begin("chat", "ann", _frames("a", "b", "c", gate=gate))
    follower = streams.follow("chat", "ann")
    assert await follower.__anext__() == "a"
    await follower.aclose()
    gate.set()
    await _done(streams, "chat", "ann")
    assert await _collect(streams.follow("chat", "ann")) == ["a", "b", "c"]


async def test_one_run_at_a_time_per_owner_and_key() -> None:
    streams = _streams()
    gate = asyncio.Event()
    first = await streams.begin("chat", "ann", _frames("a", "b", gate=gate))
    assert await streams.begin("chat", "ann", _frames("x")) is None
    assert await streams.begin("chat", "bob", _frames("x"))
    assert await streams.begin("other", "ann", _frames("x"))
    gate.set()
    await _done(streams, "chat", "ann")
    second = await streams.begin("chat", "ann", _frames("z"))
    assert second and second != first
    await _done(streams, "chat", "ann")
    assert await _collect(streams.follow("chat", "ann")) == ["z"]


async def test_stop_interrupts_the_run_and_says_so() -> None:
    streams = _streams()
    await streams.begin("chat", "ann", _frames("a", "b", gate=asyncio.Event()))
    await asyncio.sleep(QUICK)
    assert await streams.stop("chat", "ann") is True
    await _done(streams, "chat", "ann")
    assert await _collect(streams.follow("chat", "ann")) == ["a", "stopped"]
    assert await streams.stop("chat", "ann") is False
    assert await streams.stop("chat", "nobody") is False


async def test_a_failed_run_ends_with_its_error_frame() -> None:
    streams = _streams()

    async def run() -> AsyncIterator[str]:
        yield "a"
        raise ValueError("model went away")

    await streams.begin("chat", "ann", run)
    await _done(streams, "chat", "ann")
    assert await _collect(streams.follow("chat", "ann")) == ["a", "error:ValueError"]


async def test_an_awaitable_run_and_its_stage() -> None:
    streams = _streams(
        stage_of=lambda frame: (
            frame.split(":", 1)[1] if frame.startswith("stage:") else None
        )
    )

    async def run() -> AsyncIterator[str]:
        return _frames("stage:formatting", "text")()

    await streams.begin("chat", "ann", run)
    await _done(streams, "chat", "ann")
    state = await streams.now("chat", "ann")
    assert state is not None and state.stage == "formatting" and state.count == 2


async def test_a_finished_run_is_forgotten_after_its_keep_window() -> None:
    streams = _streams(keep_seconds=0.0)
    await streams.begin("chat", "ann", _frames("a"))
    deadline = time.monotonic() + WAIT_SECONDS
    while await streams.now("chat", "ann") is not None:
        assert time.monotonic() < deadline
        await asyncio.sleep(QUICK)
    assert await _collect(streams.follow("chat", "ann")) == []


def test_a_run_outlives_the_request_that_began_it_with_its_sessions() -> None:
    """The request answers before the run ends; the sessions the run opens (in
    a worker thread too) stay usable until it ends, then are closed."""
    # One connection every thread may use: the run reads in a worker thread, then on the loop.
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    streams = _streams()
    seen: dict[str, Any] = {}

    async def main() -> None:
        go_on = asyncio.Event()
        opened = asyncio.Event()

        def read() -> Session:
            session = Session(engine)
            register_request_session(session)
            session.execute(text("select 1"))
            return session

        async def run() -> AsyncIterator[str]:
            seen["session"] = await asyncio.to_thread(read)
            opened.set()
            yield "read"
            await go_on.wait()
            seen["open_after_request"] = seen["session"].in_transaction()
            seen["value"] = seen["session"].execute(text("select 2")).scalar()
            yield "done"

        async def app(scope: Any, receive: Any, send: Any) -> None:
            await streams.begin("chat", "ann", run)
            await opened.wait()

        async def receive() -> dict[str, str]:
            return {"type": "http.request"}

        async def send(message: Any) -> None:
            pass

        await RequestSessionScope(app)({"type": "http"}, receive, send)
        seen["running_after_request"] = not (await streams.now("chat", "ann")).done  # type: ignore[union-attr]
        go_on.set()
        await _done(streams, "chat", "ann")
        for _ in range(50):
            if not seen["session"].in_transaction():
                break
            await asyncio.sleep(0.02)
        seen["frames"] = await _collect(streams.follow("chat", "ann"))

    asyncio.run(main())

    assert seen["running_after_request"]
    assert seen["open_after_request"] and seen["value"] == 2
    assert seen["frames"] == ["read", "done"]
    assert not seen["session"].in_transaction()


def test_wiring_installs_the_framework_client() -> None:
    from zephyrex.extensions.database_memory.EXT_DatabaseMemory import (
        EXT_DatabaseMemory,
    )

    import zephyrex.lib.InboundSecurity as inbound

    client = AsyncMock()
    # The wiring also installs the rate-limit counter and lockout backend
    # over this mock client: neither may outlive the test.
    with (
        patch("zephyrex.logic.EventBus.set_event_bus"),
        patch.object(inbound, "_rate_limit_counter", inbound._rate_limit_counter),
        patch.object(inbound, "_lockout_backend", inbound._lockout_backend),
    ):
        EXT_DatabaseMemory.wire_framework_backends(client)
    assert detached.get_detached_streams_client() is client


# ---- shared across workers (Valkey) ------------------------------------------------------

valkey_only = pytest.mark.skipif(
    not VALKEY_SERVER, reason="ZEPHYREX_TEST_VALKEY_SERVER names no valkey-server"
)


def _worker(url: str, **overrides: Any) -> tuple[Any, DetachedStreams]:
    """One "worker": its own client (as the framework makes it) and registry."""
    from redis import asyncio as redis_asyncio

    client = redis_asyncio.from_url(url, decode_responses=False)
    return client, _streams(client=client, **overrides)


async def _close(*clients: Any) -> None:
    for client in clients:
        await client.aclose()


@valkey_only
async def test_shared_a_run_on_one_worker_is_followed_from_another(
    valkey_url: str,
) -> None:  # noqa: F811
    first_client, first = _worker(valkey_url)
    second_client, second = _worker(valkey_url)
    gate = asyncio.Event()
    run_id = await first.begin(
        "chat", "ann", _frames("a", HEARTBEAT, "b", "c", gate=gate)
    )
    assert await second.begin("chat", "ann", _frames("x")) is None
    seen: List[str] = []

    async def follow() -> None:
        async for frame in second.follow("chat", "ann"):
            seen.append(frame)
            if frame == HEARTBEAT:
                gate.set()

    await asyncio.wait_for(follow(), WAIT_SECONDS)
    assert [frame for frame in seen if frame != HEARTBEAT] == ["a", "b", "c"]
    state = await second.now("chat", "ann")
    assert state is not None and (state.id, state.done, state.count) == (
        run_id,
        True,
        3,
    )
    assert await _collect(second.follow("chat", "ann", 1)) == ["b", "c"]
    await _close(first_client, second_client)


@valkey_only
async def test_shared_stop_from_another_worker(valkey_url: str) -> None:  # noqa: F811
    first_client, first = _worker(valkey_url)
    second_client, second = _worker(valkey_url)
    await first.begin("chat", "ann", _frames("a", "b", gate=asyncio.Event()))
    deadline = time.monotonic() + WAIT_SECONDS
    while (await second.now("chat", "ann")).count < 1:  # type: ignore[union-attr]
        assert time.monotonic() < deadline
        await asyncio.sleep(QUICK)
    assert await second.stop("chat", "ann") is True
    await _done(second, "chat", "ann")
    assert await _collect(second.follow("chat", "ann")) == ["a", "stopped"]
    assert await second.stop("chat", "ann") is False
    await _close(first_client, second_client)


@valkey_only
async def test_shared_a_run_whose_worker_died_is_ended_as_lost(
    valkey_url: str,
) -> None:  # noqa: F811
    first_client, first = _worker(valkey_url, beat_seconds=3600.0)
    second_client, second = _worker(valkey_url, silent_seconds=0.2)
    await first.begin("chat", "ann", _frames("a", "b", gate=asyncio.Event()))
    # The first worker goes silent (it beats once an hour): taken as dead.
    await asyncio.sleep(0.4)
    state = await second.now("chat", "ann")
    assert state is not None and state.done
    frames = await _collect(second.follow("chat", "ann"))
    assert frames[0] == "a" and frames[-1] == f"error:{DetachedStreamLost.__name__}"
    again = await second.begin("chat", "ann", _frames("again", gate=asyncio.Event()))
    assert again
    # The silent run ending late leaves the owner's new run where it is.
    for task in list(first._tasks):
        task.cancel()
    await asyncio.sleep(0.2)
    # Read by a worker with the default silence, so the new run is not judged.
    observer = _streams(client=second_client)
    state = await observer.now("chat", "ann")
    assert state is not None and state.id == again and not state.done
    for task in list(second._tasks):
        task.cancel()
    await asyncio.sleep(0.2)
    await _close(first_client, second_client)
