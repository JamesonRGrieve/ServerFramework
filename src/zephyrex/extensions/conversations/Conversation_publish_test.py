# SPDX-License-Identifier: AGPL-3.0-or-later
"""How a conversation's events reach the event bus: in the order they were
announced, with no thread of the feed's own (so a forked worker publishes
too), and a failing or hung bus costs one write its timeout, not every write,
and never the write itself."""

import asyncio
import multiprocessing
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Any, Callable, Dict, List

import pytest
from pydantic import BaseModel

from zephyrex.extensions.conversations import BLL_Conversations
from zephyrex.extensions.conversations.BLL_Conversations import (
    MESSAGE_CREATED,
    ConversationEvent,
    announce,
)
from zephyrex.extensions.conversations.Conversations_access_test import (
    AcquaintedServer,
    auth,
)
from zephyrex.lib.Logging import logger
from zephyrex.logic.EventBus import AbstractEventBus, InMemoryEventBus, set_event_bus

# How long a test waits for an event it expects before failing.
ARRIVAL_SECONDS = 2.0


class RecordingBus(AbstractEventBus):
    """A bus that records what it is handed, after ``delay(event)`` seconds
    (a broker whose latency varies), or raises ``fails`` instead."""

    def __init__(
        self,
        delay: Callable[[Any], float] = lambda _event: 0.0,
        fails: "BaseException | None" = None,
    ) -> None:
        self.delay = delay
        self.fails = fails
        self.calls = 0
        self.events: List[Any] = []

    async def publish(self, event: BaseModel) -> None:
        self.calls += 1
        if self.fails is not None:
            raise self.fails
        await asyncio.sleep(self.delay(event))
        self.events.append(event)

    def subscribe(self, event_class: type[BaseModel], handler: Any) -> None:
        pass

    def unsubscribe(self, event_class: type[BaseModel], handler: Any) -> bool:
        return False

    async def close(self) -> None:
        pass


def _arrived(bus: RecordingBus, count: int) -> bool:
    deadline = time.monotonic() + ARRIVAL_SECONDS
    while time.monotonic() < deadline:
        if len(bus.events) >= count:
            return True
        time.sleep(0.01)
    return len(bus.events) >= count


@pytest.fixture
def bus(monkeypatch: pytest.MonkeyPatch) -> RecordingBus:
    """A recording bus as the active one, and a fresh publisher (no pause
    left by another test)."""
    recording = RecordingBus()
    monkeypatch.setattr(BLL_Conversations, "get_event_bus", lambda: recording)
    monkeypatch.setattr(BLL_Conversations, "_PUBLISHER", BLL_Conversations._Publisher())
    return recording


class TestTheOrder:
    def test_events_reach_the_bus_in_the_order_announced(
        self, bus: RecordingBus
    ) -> None:
        """The earlier events take longer on the bus than the later ones: they
        still arrive first."""
        count = 10
        bus.delay = lambda event: (count - int(event.id)) * 0.01
        for index in range(count):
            announce("c-1", MESSAGE_CREATED, str(index))
        assert _arrived(bus, count)
        assert [event.id for event in bus.events] == [str(i) for i in range(count)]

    async def test_from_a_running_loop_too(self, bus: RecordingBus) -> None:
        """Announced from code already on an event loop (the bridge's thread
        path): the same order."""
        count = 5
        bus.delay = lambda event: (count - int(event.id)) * 0.01
        for index in range(count):
            announce("c-1", MESSAGE_CREATED, str(index))
        assert _arrived(bus, count)
        assert [event.id for event in bus.events] == [str(i) for i in range(count)]


class TestNoThreadOfItsOwn:
    def test_announcing_starts_no_thread(self, bus: RecordingBus) -> None:
        announce("c-1", MESSAGE_CREATED, "m-1")
        assert _arrived(bus, 1)
        assert "conversation-feed" not in {t.name for t in threading.enumerate()}


def _announce_in_child(results: "multiprocessing.Queue[bool]") -> None:
    """In the forked worker: announce, and say whether the (inherited)
    recording bus received it."""
    recording = BLL_Conversations.get_event_bus()
    before = len(recording.events)  # type: ignore[attr-defined]
    announce("c-1", MESSAGE_CREATED, "from-the-child")
    deadline = time.monotonic() + ARRIVAL_SECONDS
    while time.monotonic() < deadline:
        if len(recording.events) > before:  # type: ignore[attr-defined]
            results.put(True)
            return
        time.sleep(0.01)
    results.put(False)


class TestAForkedWorker:
    def test_a_forked_worker_still_publishes(self, bus: RecordingBus) -> None:
        """The parent has announced (and, before, started the feed's thread);
        a worker forked from it announces too, and its bus receives it."""
        announce("c-1", MESSAGE_CREATED, "from-the-parent")
        assert _arrived(bus, 1)
        context = multiprocessing.get_context("fork")
        results: "multiprocessing.Queue[bool]" = context.Queue()
        child = context.Process(target=_announce_in_child, args=(results,))
        child.start()
        try:
            received = results.get(timeout=ARRIVAL_SECONDS * 3)
        finally:
            child.join(ARRIVAL_SECONDS * 3)
            if child.is_alive():
                child.kill()
                child.join()
        assert received, "the forked worker's event never reached its bus"
        assert child.exitcode == 0


@pytest.fixture
def warnings() -> Any:
    lines: List[str] = []
    sink = logger.add(lines.append, level="WARNING", format="{message}")
    yield lines
    logger.remove(sink)


class TestADeadBus:
    def test_a_failing_bus_is_left_alone_then_tried_again(
        self, monkeypatch: pytest.MonkeyPatch, warnings: List[str]
    ) -> None:
        """A bus that fails is not tried again inside the backoff window (one
        warning), and is tried again once the window has passed."""
        failing = RecordingBus(fails=ConnectionError("broker down"))
        monkeypatch.setattr(BLL_Conversations, "get_event_bus", lambda: failing)
        now = [1000.0]
        publisher = BLL_Conversations._Publisher(clock=lambda: now[0])
        event = ConversationEvent(conversation_id="c-1", type=MESSAGE_CREATED, id="1")

        publisher.publish(event)
        assert failing.calls == 1
        now[0] += BLL_Conversations.FEED_PUBLISH_BACKOFF - 1
        publisher.publish(event)
        assert failing.calls == 1
        assert len([line for line in warnings if "not published" in line]) == 1

        now[0] += 2
        publisher.publish(event)
        assert failing.calls == 2

    def test_a_hung_bus_costs_one_write_its_timeout(
        self, monkeypatch: pytest.MonkeyPatch, warnings: List[str]
    ) -> None:
        """A bus that never answers: the first write waits the timeout, the
        next one in the window returns without waiting."""
        monkeypatch.setattr(BLL_Conversations, "FEED_PUBLISH_TIMEOUT", 0.2)
        hung = RecordingBus(delay=lambda _event: 30.0)
        monkeypatch.setattr(BLL_Conversations, "get_event_bus", lambda: hung)
        publisher = BLL_Conversations._Publisher()
        event = ConversationEvent(conversation_id="c-1", type=MESSAGE_CREATED, id="1")

        started = time.monotonic()
        publisher.publish(event)
        first = time.monotonic() - started
        started = time.monotonic()
        publisher.publish(event)
        second = time.monotonic() - started

        assert 0.2 <= first < 2.0
        assert second < 0.05
        assert hung.calls == 1
        assert any("TimeoutError" in line for line in warnings)

    def test_a_new_bus_is_tried_at_once(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The pause is the failed bus's: a bus set in its place is used
        straight away."""
        failing = RecordingBus(fails=ConnectionError("broker down"))
        active: Dict[str, AbstractEventBus] = {"bus": failing}
        monkeypatch.setattr(BLL_Conversations, "get_event_bus", lambda: active["bus"])
        publisher = BLL_Conversations._Publisher()
        event = ConversationEvent(conversation_id="c-1", type=MESSAGE_CREATED, id="1")
        publisher.publish(event)

        healthy = RecordingBus()
        active["bus"] = healthy
        publisher.publish(event)
        assert [published.id for published in healthy.events] == ["1"]


class TestAWriteWithADeadBus(AcquaintedServer):
    def test_the_message_is_written(
        self, server, admin_a, monkeypatch: pytest.MonkeyPatch, warnings: List[str]
    ) -> None:
        """The bus refuses every event: the message is still created (201),
        and the miss is logged."""
        failing = RecordingBus(fails=ConnectionError("broker down"))
        monkeypatch.setattr(BLL_Conversations, "get_event_bus", lambda: failing)
        monkeypatch.setattr(
            BLL_Conversations, "_PUBLISHER", BLL_Conversations._Publisher()
        )
        created = server.post(
            "/v1/conversation",
            json={
                "conversation": {
                    "name": f"Dead bus {uuid.uuid4().hex[:8]}",
                    "is_group_chat": True,
                }
            },
            headers=auth(admin_a),
        )
        assert created.status_code == 201, created.text
        posted = server.post(
            "/v1/message",
            json={
                "message": {
                    "conversation_id": created.json()["conversation"]["id"],
                    "content": "Still written.",
                }
            },
            headers=auth(admin_a),
        )
        assert posted.status_code == 201, posted.text
        assert failing.calls >= 1
        assert any("not published" in line for line in warnings)


@dataclass
class _Recorded(BLL_Conversations.ConversationFeed):
    """A feed that records what the bus hands it."""

    def __post_init__(self) -> None:
        self.delivered: List[str] = []

    def deliver(self, message: BaseModel) -> None:
        self.delivered.append(str(getattr(message, "id", "")))


class TestABusSwap:
    def test_the_feed_leaves_a_swapped_out_bus(self) -> None:
        """The feed subscribed on one bus; another is set in its place. Events
        on the old bus reach it no more; events on the new one do, once."""
        old, new = InMemoryEventBus(), InMemoryEventBus()
        previous = set_event_bus(old)
        feed = _Recorded()
        try:
            feed._ensure_bus_subscription()
            set_event_bus(new)
            event = ConversationEvent(
                conversation_id="c-1", type=MESSAGE_CREATED, id="1"
            )
            asyncio.run(old.publish(event))
            assert feed.delivered == []
            asyncio.run(new.publish(event))
            assert feed.delivered == ["1"]
        finally:
            following = getattr(feed, "_following", None)
            if following is not None:
                following.stop()
            if previous is not None:
                set_event_bus(previous)
