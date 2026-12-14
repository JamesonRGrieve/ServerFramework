# SPDX-License-Identifier: AGPL-3.0-or-later
"""Cross-process event bus seam (Item 42).

Hooks are the recommended in-process cross-cutting seam; this bus is the
opt-in escape hatch for cross-process / cross-service fan-out (billing
to invoicing, signups to marketing, audit to SIEM, etc.). Events are
typed Pydantic models with versioning; backward-compatibility rules
(additive-only fields, no renames, no narrowed types) are enforced by
the schema-compatibility checker (`logic/EventBus_SchemaCheck.py`) which
runs in CI against committed event-schema snapshots.

Decision rule
-------------
- In-process cross-cutting concerns: use hooks (``@hook_bll``). Hooks
  remain the recommended seam for in-process composition.
- Cross-process / cross-service fan-out: use this event bus. The bus is
  opt-in -- only reach for it when you need to cross a process or
  service boundary.

Outbox integration
------------------
When a BLL hook needs transactional atomicity between the local mutation
and the published event, route the publish through the outbox (Item 35)
rather than calling ``bus.publish`` directly. The outbox owns
at-least-once durability across restarts; the bus owns the wire-format
contract.

Architecture (Item 42 follow-up)
--------------------------------
The Kafka/NATS/Redis-Streams adapters are now real, not stubs. Their
backbone is :class:`BrokerTransport`, a small ABC with a ``send(topic,
payload)``/``subscribe(topic, handler)``/``close()`` surface. Adapters
delegate every operation to the transport, which means:

* The publish/subscribe semantics (event-class keying, JSON serialization,
  swallowed-handler-error policy) live in one place — the adapter — and
  are exercised by the in-memory transport in tests without standing up
  a real broker.
* Production deployments install the optional pip extra and pass a
  concrete transport; the adapters do not import the broker SDK at module
  load time, so the framework loads cleanly without it.

This module ships:
    - AbstractEventBus: typed publish/subscribe contract
    - InMemoryEventBus: in-process default for tests + single-process
    - BrokerTransport: pluggable transport ABC
    - InMemoryBrokerTransport: real-publish/real-subscribe transport for
      tests
    - KafkaEventBus / NATSEventBus / RedisStreamsEventBus: real adapters
      delegating to a BrokerTransport (in-memory by default; production
      transports are imported lazily via factory methods that hint at
      the required pip extra)
    - on_event decorator: subscribe a handler

The bus is fed by the outbox (Item 35) when transactional publish-
and-local-mutation atomicity is required. See Item 28's
QueueConsumerService for the runtime that drains subscribed handlers.

Error semantics
---------------
``InMemoryEventBus`` propagates handler exceptions to the publisher: the
in-memory adapter exists for in-process semantics where the caller owns
the contract, so swallowing would hide real bugs in tests. The broker
adapters (Kafka/NATS/Redis) swallow per-handler errors and emit a
``logger.error(...)`` so cross-process fan-out cannot let one bad
subscriber break the publisher; the failing payload is forwarded to the
configured DLQ topic when one is supplied.
"""

import asyncio
import json
import logging
import threading
from abc import ABC, abstractmethod
from collections import defaultdict, deque
from collections.abc import Awaitable, Callable, Coroutine, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Optional, TypeVar

from pydantic import BaseModel

_logger = logging.getLogger(__name__)

T = TypeVar("T", bound=BaseModel)
_E = TypeVar("_E")

# How many of its most recent publishes an ``InMemoryEventBus`` keeps for
# inspection. The bus is the process default, so an unbounded record would grow
# with every event a long-running server publishes.
PUBLISHED_HISTORY_SIZE = 1000
EventHandler = Callable[[BaseModel], Awaitable[None] | None]

# Set inside publish_soon's last resort, a loop made for one publish, so that
# loop is never taken for the bus's home.
_on_a_passing_loop: ContextVar[bool] = ContextVar(
    "event_bus_on_a_passing_loop", default=False
)


def _without(entries: list[_E], matches: Callable[[_E], bool], once: bool) -> list[_E]:
    """``entries`` less every match, or (``once``) less the last match only."""
    if not once:
        return [entry for entry in entries if not matches(entry)]
    for index in range(len(entries) - 1, -1, -1):
        if matches(entries[index]):
            return entries[:index] + entries[index + 1 :]
    return list(entries)


class AbstractEventBus(ABC):
    """Typed publish/subscribe contract.

    Implementations must:
    - publish(event) atomically (synchronously durable for kafka/redis;
      best-effort for in-memory).
    - subscribe(event_class, handler) registers a handler keyed by the
      event's full class name.
    - unsubscribe(event_class, handler) removes it again, idempotently.
    - close() cleanly drains subscribers.
    """

    @abstractmethod
    async def publish(self, event: BaseModel) -> None: ...

    @abstractmethod
    def subscribe(
        self, event_class: type[BaseModel], handler: EventHandler
    ) -> None: ...

    @abstractmethod
    def unsubscribe(self, event_class: type[BaseModel], handler: EventHandler) -> bool:
        """``handler`` gets no more ``event_class`` events: every registration
        of it goes. Whether it had one; a second call is a no-op."""

    def _unsubscribe_one(
        self, event_class: type[BaseModel], handler: EventHandler
    ) -> bool:
        """Remove the most recent registration of ``handler`` only, so a block
        or a follower that added one leaves any other registration in place.
        A bus without its own falls back to removing them all."""
        return self.unsubscribe(event_class, handler)

    @contextmanager
    def subscription(
        self, event_class: type[BaseModel], handler: EventHandler
    ) -> Iterator[None]:
        """``handler`` subscribed for the length of the block; leaving it
        removes that registration only."""
        self.subscribe(event_class, handler)
        try:
            yield
        finally:
            self._unsubscribe_one(event_class, handler)

    @abstractmethod
    async def close(self) -> None: ...

    # The loop this bus was first used on from async code (its transport's
    # connections belong to it), and publishes in flight on it.
    _home_loop: Optional[asyncio.AbstractEventLoop] = None
    _soon: Optional[set] = None

    def note_home_loop(self) -> None:
        """Record the running loop as this bus's home, if it has no live one.

        The app's lifespan calls this on the active bus once startup is done,
        so a worker whose first publish comes from a thread (a sync route, a
        hook run off the loop) still finds the loop the transport belongs to.
        Every publish and subscribe on a loop calls it too."""
        self._note_home_loop()

    def _note_home_loop(self) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if _on_a_passing_loop.get():
            return
        home = self._home_loop
        if home is None or home.is_closed():
            self._home_loop = loop

    def publish_soon(self, event: BaseModel) -> None:
        """Publish from synchronous code (a manager hook), without waiting.

        On a thread running an event loop the publish is a task there. From
        any other thread (a sync route on the threadpool, a job) it runs on
        the bus's home loop, the one its transport's connections belong to.
        With no loop at all (a script, the CLI) it runs here to completion.

        Never on a loop of its own: a broker's connections belong to the
        loop they opened on, so a publish driven on a short-lived loop (as
        ``_cache_sync_run`` drives one) failed with "Event loop is closed"
        and left its wiring tasks pending, and the change was lost (rooms on
        rpg-ai dev, 2026-12-14: 91 room events lost in 33 minutes)."""
        try:
            loop: Optional[asyncio.AbstractEventLoop] = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop is not None:
            self._note_home_loop()
            task = loop.create_task(self.publish(event))
            if self._soon is None:
                self._soon = set()
            self._soon.add(task)
            task.add_done_callback(self._published_soon)
            return
        home = self._home_loop
        if home is not None and home.is_running() and not home.is_closed():
            future = asyncio.run_coroutine_threadsafe(self.publish(event), home)
            future.add_done_callback(self._published_soon)
            return
        asyncio.run(self._publish_on_a_passing_loop(event))

    async def _publish_on_a_passing_loop(self, event: BaseModel) -> None:
        """Publish on a loop made for this one call. That loop closes when
        the call ends, so it is never recorded as the bus's home: recorded,
        every later publish would find a dead home and take this path again,
        and a thread publishing meanwhile would hand its event to a loop
        about to close (rpg-ai dev, 2026-12-14: 278 room events lost)."""
        _on_a_passing_loop.set(True)
        await self.publish(event)

    def _published_soon(self, done: Any) -> None:
        if self._soon is not None:
            self._soon.discard(done)
        if done.cancelled():
            return
        error = done.exception()
        if error is not None:
            _logger.error(
                "Event bus: a publish from synchronous code failed, and the "
                "event is lost: %s: %s",
                type(error).__name__,
                error,
            )


class InMemoryEventBus(AbstractEventBus):
    """In-process default; subscribers run on the publishing event loop.

    Use for tests and single-process deployments. NOT durable across
    process restarts. Use Kafka/NATS/Redis adapters for cross-process
    fan-out.
    """

    def __init__(self) -> None:
        # Each list is replaced, never changed in place, under the lock:
        # publish iterates whichever list it read.
        self._subscribers: dict[str, list[EventHandler]] = {}
        self._lock = threading.Lock()
        self._published_events: deque[BaseModel] = deque(maxlen=PUBLISHED_HISTORY_SIZE)
        self._closed = False

    async def publish(self, event: BaseModel) -> None:
        self._note_home_loop()
        if self._closed:
            raise RuntimeError("Event bus is closed; cannot publish")
        self._published_events.append(event)
        key = f"{event.__class__.__module__}.{event.__class__.__name__}"
        for handler in self._subscribers.get(key, ()):
            result = handler(event)
            if hasattr(result, "__await__"):
                await result  # type: ignore[misc]

    def subscribe(self, event_class: type[BaseModel], handler: EventHandler) -> None:
        key = f"{event_class.__module__}.{event_class.__name__}"
        with self._lock:
            self._subscribers[key] = [*self._subscribers.get(key, ()), handler]

    def unsubscribe(self, event_class: type[BaseModel], handler: EventHandler) -> bool:
        return self._remove(event_class, handler, once=False)

    def _unsubscribe_one(
        self, event_class: type[BaseModel], handler: EventHandler
    ) -> bool:
        return self._remove(event_class, handler, once=True)

    def _remove(
        self, event_class: type[BaseModel], handler: EventHandler, *, once: bool
    ) -> bool:
        key = f"{event_class.__module__}.{event_class.__name__}"
        with self._lock:
            handlers = self._subscribers.get(key, [])
            kept = _without(handlers, lambda registered: registered == handler, once)
            if kept:
                self._subscribers[key] = kept
            else:
                self._subscribers.pop(key, None)
        return len(kept) != len(handlers)

    async def close(self) -> None:
        self.close_now()

    def close_now(self) -> None:
        """``close`` without the await, which an in-memory bus never needs:
        for a synchronous caller that swaps it out."""
        self._closed = True
        with self._lock:
            self._subscribers.clear()

    @property
    def published_events(self) -> list[BaseModel]:
        """The most recent publishes, oldest first (at most ``PUBLISHED_HISTORY_SIZE``)."""
        return list(self._published_events)


# ---------------------------------------------------------------------------
# Broker transport abstraction (Item 42 follow-up)
# ---------------------------------------------------------------------------


class BrokerTransport(ABC):
    """Pluggable transport for the broker-backed event bus adapters.

    Adapters (Kafka/NATS/Redis-Streams) delegate every wire-level
    operation to a concrete transport. The contract is intentionally
    narrow so that:

    * production transports wrap the relevant SDK with no semantic
      transformation (the adapter owns serialization and dispatch);
    * the in-memory transport mimics broker semantics (subscriber loops,
      isolated topics) without external dependencies.

    Topic strings are opaque to the transport; the adapter builds them
    from event-class names so multiple adapters can share one transport
    without colliding.
    """

    @abstractmethod
    async def send(self, topic: str, payload: bytes) -> None:
        """Publish ``payload`` to ``topic``."""

    @abstractmethod
    async def subscribe(
        self, topic: str, handler: Callable[[bytes], Awaitable[None]]
    ) -> None:
        """Register an async handler for messages on ``topic``."""

    @abstractmethod
    async def close(self) -> None:
        """Drain subscribers and tear down any held connections."""

    async def broadcast(self, topic: str, payload: bytes) -> None:
        """Publish ``payload`` to every subscriber in every process (see
        ``is_broadcast``). A transport whose ``send`` already reaches every
        subscriber (the in-process one) needs nothing more; one that shares
        work across consumers (a consumer group) overrides this."""
        await self.send(topic, payload)

    async def subscribe_broadcast(
        self, topic: str, handler: Callable[[bytes], Awaitable[None]]
    ) -> None:
        """Receive every ``broadcast`` on ``topic`` in this process."""
        await self.subscribe(topic, handler)


class InMemoryBrokerTransport(BrokerTransport):
    """Real publish/subscribe semantics, in-process. Production transports
    must mirror these semantics: per-topic isolation, per-subscriber
    invocation, swallowed handler errors logged but not raised."""

    def __init__(self) -> None:
        self._subscribers: dict[str, list[Callable[[bytes], Awaitable[None]]]] = (
            defaultdict(list)
        )
        self._closed = False

    async def send(self, topic: str, payload: bytes) -> None:
        if self._closed:
            raise RuntimeError("Broker transport is closed; cannot send")
        for handler in list(self._subscribers.get(topic, [])):
            try:
                await handler(payload)
            except Exception as exc:  # noqa: BLE001
                # Cross-process semantics: a subscriber error must not
                # take the publisher down. Log + swallow.
                _logger.error(
                    "InMemoryBrokerTransport handler error on topic %r: %s",
                    topic,
                    exc,
                )

    async def subscribe(
        self, topic: str, handler: Callable[[bytes], Awaitable[None]]
    ) -> None:
        if self._closed:
            raise RuntimeError("Broker transport is closed; cannot subscribe")
        self._subscribers[topic].append(handler)

    async def close(self) -> None:
        self._closed = True
        self._subscribers.clear()


# ---------------------------------------------------------------------------
# Real broker adapters (Item 42)
# ---------------------------------------------------------------------------


def is_broadcast(event_class: type[BaseModel]) -> bool:
    """Whether every process must receive each event of this class (a class
    declaring ``broadcast: ClassVar[bool] = True``): live streams (rooms,
    live_sync) whose listeners are spread over the server's processes. Other
    events are work, handled once by whichever process takes it."""
    return getattr(event_class, "broadcast", False) is True


class _BrokerEventBus(AbstractEventBus):
    """Shared adapter base for broker-backed buses.

    Owns the wire-format contract (event-class topic key + JSON encoding)
    and the swallow-and-DLQ error policy. Concrete subclasses pick a
    `BrokerTransport` and supply the topic-key strategy.

    Subclasses must override `_topic_for(event_class)` if they want to
    customize the topic naming (e.g. Kafka conventions vs NATS subjects).
    """

    def __init__(
        self,
        transport: BrokerTransport | None = None,
        dlq_topic: str | None = None,
    ) -> None:
        self._transport = transport or InMemoryBrokerTransport()
        self._dlq_topic = dlq_topic
        # Map topic key → list of (event_class, handler) so dispatch can
        # decode the bytes back into the right Pydantic class on receive.
        # Lists are replaced, never changed in place, under the lock.
        self._handlers: dict[str, list[tuple]] = {}
        self._lock = threading.Lock()
        # Topics wired (or being wired) on the transport, and topics a
        # subscribe made with no running loop: those wire on the next
        # subscribe or publish that runs on one.
        self._subscribed_topics: set = set()
        self._unwired: dict[str, bool] = {}
        self._wiring: set[asyncio.Task] = set()

    @staticmethod
    def _topic_for(event_class: type[BaseModel]) -> str:
        return f"{event_class.__module__}.{event_class.__name__}"

    async def publish(self, event: BaseModel) -> None:
        self._note_home_loop()
        if self._unwired or self._wiring:
            await self._wire_unwired()
        topic = self._topic_for(event.__class__)
        payload = json.dumps(event.model_dump()).encode("utf-8")
        if is_broadcast(event.__class__):
            await self._transport.broadcast(topic, payload)
        else:
            await self._transport.send(topic, payload)

    def subscribe(self, event_class: type[BaseModel], handler: EventHandler) -> None:
        topic = self._topic_for(event_class)
        with self._lock:
            self._handlers[topic] = [
                *self._handlers.get(topic, ()),
                (event_class, handler),
            ]
            if topic not in self._subscribed_topics:
                self._unwired.setdefault(topic, is_broadcast(event_class))
        # Wiring on the transport is async: it runs on the running loop. A
        # caller with none (a swap at import or in a sync test) leaves the
        # topic unwired until a subscribe or publish runs on one; a throwaway
        # loop would start the transport's consumer where nothing serves it.
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._note_home_loop()
        for wire in self._take_unwired():
            task = loop.create_task(wire)
            self._wiring.add(task)
            task.add_done_callback(self._wired)

    def _take_unwired(self) -> list[Coroutine[Any, Any, None]]:
        """Claim every unwired topic, marking it subscribed, so it is wired once."""
        with self._lock:
            unwired, self._unwired = self._unwired, {}
            self._subscribed_topics.update(unwired)
        return [
            self._wire_subscription(topic, broadcast)
            for topic, broadcast in unwired.items()
        ]

    async def _wire_unwired(self) -> None:
        """Wire every unwired topic, and wait for wiring a subscribe scheduled
        on this loop, so a publish right after a subscribe reaches it."""
        for wire in self._take_unwired():
            try:
                await wire
            except Exception as exc:  # noqa: BLE001
                _logger.error("Event bus could not wire a topic: %s", exc)
        loop = asyncio.get_running_loop()
        scheduled = [task for task in self._wiring if task.get_loop() is loop]
        if scheduled:
            # Failures are logged by the tasks' own callback.
            await asyncio.gather(*scheduled, return_exceptions=True)

    def _wired(self, task: asyncio.Task) -> None:
        self._wiring.discard(task)
        if not task.cancelled() and task.exception() is not None:
            _logger.error("Event bus could not wire a topic: %s", task.exception())

    def unsubscribe(self, event_class: type[BaseModel], handler: EventHandler) -> bool:
        """The topic stays wired on the transport (it has no unsubscribe);
        with no handlers left, its dispatch delivers to no one."""
        return self._remove(event_class, handler, once=False)

    def _unsubscribe_one(
        self, event_class: type[BaseModel], handler: EventHandler
    ) -> bool:
        return self._remove(event_class, handler, once=True)

    def _remove(
        self, event_class: type[BaseModel], handler: EventHandler, *, once: bool
    ) -> bool:
        topic = self._topic_for(event_class)
        with self._lock:
            entries = self._handlers.get(topic, [])
            kept = _without(entries, lambda entry: entry[1] == handler, once)
            if kept:
                self._handlers[topic] = kept
            else:
                self._handlers.pop(topic, None)
        return len(kept) != len(entries)

    async def _wire_subscription(self, topic: str, broadcast: bool = False) -> None:
        dispatch = self._dispatch_factory(topic)
        try:
            if broadcast:
                await self._transport.subscribe_broadcast(topic, dispatch)
            else:
                await self._transport.subscribe(topic, dispatch)
        except Exception:
            # Not wired: the next subscribe or publish on a loop tries again.
            with self._lock:
                self._subscribed_topics.discard(topic)
                self._unwired.setdefault(topic, broadcast)
            raise

    def _dispatch_factory(self, topic: str) -> Callable[[bytes], Awaitable[None]]:
        async def _dispatch(payload: bytes) -> None:
            for event_class, handler in self._handlers.get(topic, ()):
                try:
                    event = event_class.model_validate_json(payload)
                except Exception as exc:  # noqa: BLE001
                    _logger.error("Broker payload decode failed for %s: %s", topic, exc)
                    if self._dlq_topic:
                        await self._transport.send(self._dlq_topic, payload)
                    continue
                try:
                    result = handler(event)
                    if hasattr(result, "__await__"):
                        await result
                except Exception as exc:  # noqa: BLE001
                    _logger.error("Broker subscriber failed on %s: %s", topic, exc)
                    if self._dlq_topic:
                        try:
                            await self._transport.send(self._dlq_topic, payload)
                        except Exception:  # noqa: BLE001
                            _logger.error(
                                "DLQ forward failed for topic %s", self._dlq_topic
                            )

        return _dispatch

    async def close(self) -> None:
        for task in list(self._wiring):
            task.cancel()
        await self._transport.close()
        with self._lock:
            self._handlers.clear()
            self._subscribed_topics.clear()
            self._unwired.clear()


class KafkaEventBus(_BrokerEventBus):
    """Kafka-backed event bus.

    The framework's core does NOT import the Kafka SDK directly — that
    would put the redis-py / aiokafka / nats-py dependencies into core,
    which conflicts with the framework's "extensions own external
    backends" pattern. Instead, callers construct this bus with a
    ``BrokerTransport`` produced by an extension:

        from zephyrex.logic.EventBus import KafkaEventBus
        bus = KafkaEventBus(transport=ext_kafka_provider.build_transport(instance))

    Tests use ``InMemoryBrokerTransport`` (this module) for in-process
    broker semantics without an SDK dependency.
    """


class NATSEventBus(_BrokerEventBus):
    """NATS-backed event bus.

    See :class:`KafkaEventBus` for the construction shape — the framework's
    core does not import ``nats-py``; the transport comes from a NATS
    extension at composition time.
    """


class RedisStreamsEventBus(_BrokerEventBus):
    """Valkey/Redis-Streams-backed event bus.

    The framework's core does not import ``redis-py``; the transport
    comes from the DatabaseMemory extension (``EXT_DatabaseMemory``,
    Item 98) — specifically from its default reference provider
    ``PRV_Valkey``. Wire it via:

        from zephyrex.extensions.database_memory.EXT_DatabaseMemory import (
            EXT_DatabaseMemory,
        )
        provider = EXT_DatabaseMemory.get_root_instance()  # PRV_Valkey
        transport = provider.build_streams_transport(
            instance, consumer_group="zephyrex"
        )
        bus = RedisStreamsEventBus(transport=transport, dlq_topic="events.dlq")

    The class name retains "RedisStreams" because that's the wire-protocol
    feature it consumes — Valkey, Redis OSS, Redis Inc.'s commercial
    distribution, KeyDB, and DragonflyDB all expose Streams identically.
    The *extension* is named "database_memory" per the framework's
    "extensions are named for protocol families" policy (Item 98); the
    bus consumes whatever transport that extension's chosen provider
    hands it.
    """


_active_bus: AbstractEventBus = InMemoryEventBus()
_followers: list["Following"] = []
_followers_lock = threading.RLock()


class Following:
    """A subscription that moves with the active bus (see :func:`follow`)."""

    def __init__(self, event_class: type[BaseModel], handler: EventHandler) -> None:
        self.event_class = event_class
        self.handler = handler
        self.bus: Optional[AbstractEventBus] = None

    def _move_to(self, bus: Optional[AbstractEventBus]) -> None:
        if self.bus is not None:
            self.bus._unsubscribe_one(self.event_class, self.handler)
        if bus is not None:
            bus.subscribe(self.event_class, self.handler)
        self.bus = bus

    def stop(self) -> None:
        """Unsubscribe, and stop following; a second call is a no-op."""
        with _followers_lock:
            if self in _followers:
                _followers.remove(self)
            self._move_to(None)

    def __enter__(self) -> "Following":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.stop()


def follow(event_class: type[BaseModel], handler: EventHandler) -> Following:
    """Subscribe ``handler`` to the active bus, and keep it on whichever bus
    is active: :func:`set_event_bus` moves it off the old bus onto the new.
    For process-wide subscribers (a conversation feed, a room), which would
    otherwise stay on a swapped-out bus and keep it, and its handlers,
    alive."""
    following = Following(event_class, handler)
    with _followers_lock:
        _followers.append(following)
        following._move_to(_active_bus)
    return following


def set_event_bus(bus: AbstractEventBus) -> AbstractEventBus:
    """Make ``bus`` the active bus, moving every :func:`follow` subscription
    onto it, and return the bus it replaced.

    The caller owns the replaced bus and should close it. Until then a broker
    bus's transport consumer keeps it alive, delivering to no one (its
    followers have left)."""
    global _active_bus
    with _followers_lock:
        replaced = _active_bus
        if bus is replaced:
            return replaced
        _active_bus = bus
        for following in list(_followers):
            following._move_to(bus)
    return replaced


def get_event_bus() -> AbstractEventBus:
    return _active_bus


def on_event(event_class: type[BaseModel]):
    """Decorator: subscribe a handler to an event class on the active bus.

    The handler stays on whichever bus is active: it follows
    ``set_event_bus`` (see :func:`follow`).

    Usage::

        @on_event(UserCreated)
        async def send_welcome(event: UserCreated):
            await mailer.send(...)
    """

    def deco(fn: EventHandler) -> EventHandler:
        follow(event_class, fn)
        return fn

    return deco


__all__ = [
    "AbstractEventBus",
    "BrokerTransport",
    "EventHandler",
    "Following",
    "InMemoryBrokerTransport",
    "InMemoryEventBus",
    "KafkaEventBus",
    "NATSEventBus",
    "RedisStreamsEventBus",
    "follow",
    "get_event_bus",
    "on_event",
    "set_event_bus",
]
