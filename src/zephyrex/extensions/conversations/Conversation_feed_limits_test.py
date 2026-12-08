# SPDX-License-Identifier: AGPL-3.0-or-later
"""What one user's live feeds may cost a process, and where a write publishes.

Regression (ext audit S2): ``GET /v1/conversation/{id}/events`` let one user
open any number of streams, each a coroutine and a 256-event queue, so a
single account could exhaust a worker's memory. A user now holds at most
``CONVERSATION_FEED_MAX_STREAMS_PER_USER`` (declared, default 8) at once in a
process; one more is a 429 until another closes.

Regression (ext audit M3): a write made on a request's worker thread
published its feed event through ``asyncio.run``, a new event loop made and
thrown away for every message written. It now publishes on the request's own
loop."""

import asyncio
from typing import Any, List

import pytest
from fastapi import HTTPException
from starlette.concurrency import run_in_threadpool

from zephyrex.extensions.conversations import BLL_Conversations
from zephyrex.extensions.conversations.BLL_Conversations import (
    ConversationEvent,
    ConversationFeed,
)
from zephyrex.extensions.conversations.EXT_Conversations import EXT_Conversations

# Named here, not imported, so this module runs against the code before the fix.
FEED_STREAMS_SETTING = "CONVERSATION_FEED_MAX_STREAMS_PER_USER"


def _feed() -> ConversationFeed:
    """A feed of its own, not subscribed to any bus."""
    feed = ConversationFeed()
    feed._following = object()
    return feed


def test_a_user_holds_at_most_the_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(FEED_STREAMS_SETTING, "2")

    async def follow() -> None:
        feed = _feed()
        first = feed.join("one", "ana")
        feed.join("two", "ana")
        with pytest.raises(HTTPException) as refused:
            feed.join("three", "ana")
        assert refused.value.status_code == 429
        # The limit is each user's own; someone else still follows.
        feed.join("three", "ben")
        # A stream that closes makes room for another.
        feed.leave("one", first)
        feed.join("three", "ana")
        assert sorted(feed.listening("three")) == ["ana", "ben"]

    asyncio.run(follow())


def test_the_limit_is_declared() -> None:
    assert EXT_Conversations._env.get(FEED_STREAMS_SETTING) == "8"


class _Bus:
    """Records the loop each event was published on."""

    def __init__(self) -> None:
        self.loops: List[asyncio.AbstractEventLoop] = []

    async def publish(self, event: Any) -> None:
        self.loops.append(asyncio.get_running_loop())


def _event() -> ConversationEvent:
    return ConversationEvent(conversation_id="c", type="message.created", id="1")


def test_a_write_on_a_worker_thread_publishes_on_its_own_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bus = _Bus()
    monkeypatch.setattr(BLL_Conversations, "get_event_bus", lambda: bus)
    publisher = BLL_Conversations._Publisher()

    async def request() -> asyncio.AbstractEventLoop:
        for _ in range(3):
            await run_in_threadpool(publisher.publish, _event())
        return asyncio.get_running_loop()

    loop = asyncio.run(request())
    assert bus.loops == [loop, loop, loop]


def test_a_write_outside_any_request_still_publishes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bus = _Bus()
    monkeypatch.setattr(BLL_Conversations, "get_event_bus", lambda: bus)
    BLL_Conversations._Publisher().publish(_event())
    assert len(bus.loops) == 1
