# SPDX-License-Identifier: AGPL-3.0-or-later
"""The bus GraphQL subscription events travel on.

With a Valkey configured (``DATABASE_MEMORY_URL``, else ``VALKEY_URI``, else
``VALKEY_URL``: the resolution ``PRV_Valkey`` uses; no URL means no Valkey),
events go over the EventBus's Valkey transport, so a subscriber on one worker
hears an event published by another. Without one they stay in the process,
reaching that worker's subscribers only.

A worker listens on one Valkey pub/sub topic and fans events out to its own
subscribers by channel, so it holds one connection, not one per model. A
Valkey that drops at run time costs events, never requests (see
``SubscriptionBus``).
Events name a row by id only; each subscriber re-reads it as itself.

The bus is started in the app's lifespan and stopped on shutdown. A Valkey
that is configured but does not answer at startup does not take the app
down: the error is logged and the worker falls back to the in-process bus.
"""

from __future__ import annotations

import asyncio
import json
import time
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Callable, Dict, Optional, Set
from urllib.parse import urlsplit

from zephyrex.lib.Environment import env
from zephyrex.lib.Logging import logger

TOPIC = "graphql.events"
PING_TIMEOUT_SECONDS = 5.0
# A write path's publish never waits longer than this for Valkey.
PUBLISH_TIMEOUT_SECONDS = 1.0
# Lost-connection warnings: at most one per interval, with a count.
WARN_INTERVAL_SECONDS = 60.0
RECONNECT_MAX_SECONDS = 10.0
# Events a slow subscriber may fall behind by before it loses the newest.
QUEUE_LIMIT = 1000


def configured_valkey_url() -> Optional[str]:
    """The Valkey URL the deployment names, or ``None`` for none."""
    for name in ("DATABASE_MEMORY_URL", "VALKEY_URI", "VALKEY_URL"):
        value = (env(name) or "").strip()
        if value:
            return value
    return None


def redacted(url: str) -> str:
    """``url`` without its credentials, for logs."""
    parts = urlsplit(url)
    host = parts.hostname or "?"
    port = f":{parts.port}" if parts.port else ""
    return f"{parts.scheme}://{host}{port}{parts.path}"


class _Throttled:
    """A warning logged at most once per ``WARN_INTERVAL_SECONDS``, naming
    how many were held back."""

    def __init__(self) -> None:
        self._last = float("-inf")
        self._held = 0

    def warn(self, message: str) -> None:
        now = time.monotonic()
        if now - self._last < WARN_INTERVAL_SECONDS:
            self._held += 1
            return
        held, self._held, self._last = self._held, 0, now
        suffix = f" ({held} more since the last warning)" if held else ""
        logger.warning(message + suffix)


class SubscriptionBus:
    """Publish ``(channel, message)`` and subscribe to a channel's messages.

    ``transport`` is a ``BrokerTransport`` (``broadcast`` / ``close``)
    reaching every worker, and ``client`` returns the Valkey client this
    worker listens with; both ``None`` for the in-process bus.

    Valkey going away at run time costs events, never requests: a publish
    gives up after ``PUBLISH_TIMEOUT_SECONDS`` and is logged (throttled),
    not raised; the listener logs the lost connection (throttled), backs
    off and resubscribes, and the open subscriptions carry on once it is
    back. Pub/sub keeps nothing, so what was published meanwhile is lost.
    """

    def __init__(
        self, transport: Any = None, client: Optional[Callable[[], Any]] = None
    ) -> None:
        self.transport = transport
        self._client = client
        self._subscribers: Dict[str, Set["asyncio.Queue[Optional[str]]"]] = {}
        self._closed = False
        self._connected = False
        self._listener: Optional["asyncio.Task[None]"] = None
        self._publish_failures = _Throttled()
        self._listen_failures = _Throttled()
        # The loop the bus was connected on, where a publish made from
        # another thread (a sync endpoint's commit) is run.
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._in_flight: Set["asyncio.Future[None]"] = set()

    @property
    def shared(self) -> bool:
        """Whether events reach every worker (Valkey), not this one only."""
        return self.transport is not None

    async def connect(self) -> None:
        """Start listening; for Valkey, on the one topic every worker shares.
        Idempotent: listening twice would deliver every event twice."""
        if self._connected:
            return
        self._loop = asyncio.get_running_loop()
        if self.transport is not None and self._client is not None:
            # Subscribed before returning, so a publish right after is heard.
            pubsub = await self._subscribe_pubsub()
            self._listener = asyncio.create_task(self._listen(pubsub))
        self._connected = True

    async def close(self) -> None:
        """Stop listening, release the transport and end every subscription."""
        self._closed = True
        listener, self._listener = self._listener, None
        if listener is not None:
            listener.cancel()
            try:
                await listener
            except (asyncio.CancelledError, Exception):
                pass
        transport, self.transport = self.transport, None
        if transport is not None:
            await transport.close()
        for queues in list(self._subscribers.values()):
            for queue in list(queues):
                _offer(queue, None)

    async def publish(self, channel: str, message: str) -> None:
        if self._closed:
            return
        if self.transport is not None:
            # Every worker hears it on the shared topic, this one included.
            envelope = json.dumps({"channel": channel, "message": message})
            try:
                await asyncio.wait_for(
                    self.transport.broadcast(TOPIC, envelope.encode()),
                    timeout=PUBLISH_TIMEOUT_SECONDS,
                )
            except Exception as error:
                self._publish_failures.warn(
                    "GraphQL subscriptions: an event could not be published to "
                    f"Valkey ({type(error).__name__}: {error}); it is lost"
                )
        else:
            self._deliver(channel, message)

    def publish_soon(self, channel: str, message: str) -> None:
        """Publish from synchronous code (a commit), without waiting.

        On a thread running an event loop the publish is scheduled there.
        From any other thread (a sync endpoint in the threadpool, a job) it
        runs on the loop the bus was connected on. With no loop at all (a
        script, the CLI) an in-process bus delivers at once, since no
        subscriber can be waiting on a loop that does not exist; a Valkey
        bus has no loop to publish on, and the event is not sent."""
        if self._closed:
            return
        try:
            loop: Optional[asyncio.AbstractEventLoop] = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop is not None:
            task = loop.create_task(self.publish(channel, message))
            self._in_flight.add(task)
            task.add_done_callback(self._in_flight.discard)
            return
        home = self._loop
        if home is not None and home.is_running() and not home.is_closed():
            asyncio.run_coroutine_threadsafe(self.publish(channel, message), home)
            return
        if self.transport is None:
            self._deliver(channel, message)

    @asynccontextmanager
    async def subscribe(self, channel: str) -> AsyncIterator[AsyncIterator[str]]:
        queue: "asyncio.Queue[Optional[str]]" = asyncio.Queue(maxsize=QUEUE_LIMIT)
        self._subscribers.setdefault(channel, set()).add(queue)
        try:
            yield _Messages(queue)
        finally:
            queues = self._subscribers.get(channel)
            if queues is not None:
                queues.discard(queue)
                if not queues:
                    del self._subscribers[channel]

    def subscribed(self, channel: str) -> bool:
        return bool(self._subscribers.get(channel))

    async def _subscribe_pubsub(self) -> Any:
        assert self._client is not None
        pubsub = self._client().pubsub()
        try:
            await pubsub.subscribe(_wire_channel())
        except BaseException:
            await _close_quietly(pubsub)
            raise
        return pubsub

    async def _listen(self, pubsub: Any) -> None:
        """Hear the shared topic until closed, reconnecting when Valkey drops."""
        backoff = 0.5
        while not self._closed:
            try:
                if pubsub is None:
                    pubsub = await self._subscribe_pubsub()
                    logger.info("GraphQL subscriptions: listening on Valkey again")
                message = await pubsub.get_message(
                    ignore_subscribe_messages=True, timeout=1.0
                )
                backoff = 0.5
                if message is not None and message.get("type") == "message":
                    await self._receive(message["data"])
            except asyncio.CancelledError:
                await _close_quietly(pubsub)
                raise
            except Exception as error:
                self._listen_failures.warn(
                    "GraphQL subscriptions: lost the Valkey listener "
                    f"({type(error).__name__}: {error}); reconnecting"
                )
                await _close_quietly(pubsub)
                pubsub = None
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, RECONNECT_MAX_SECONDS)
        await _close_quietly(pubsub)

    async def _receive(self, payload: bytes) -> None:
        try:
            envelope = json.loads(payload)
            channel, message = envelope["channel"], envelope["message"]
        except (TypeError, ValueError, KeyError):
            return
        if isinstance(channel, str) and isinstance(message, str):
            self._deliver(channel, message)

    def _deliver(self, channel: str, message: str) -> None:
        for queue in list(self._subscribers.get(channel, ())):
            _offer(queue, message)


def _wire_channel() -> str:
    """The pub/sub channel the transport's ``broadcast(TOPIC, ...)`` uses."""
    from zephyrex.extensions.database_memory.PRV_Valkey import BROADCAST_PREFIX

    return f"{BROADCAST_PREFIX}{TOPIC}"


async def _close_quietly(pubsub: Any) -> None:
    if pubsub is None:
        return
    try:
        await pubsub.aclose()
    except Exception:
        pass


def _offer(queue: "asyncio.Queue[Optional[str]]", item: Optional[str]) -> None:
    try:
        queue.put_nowait(item)
    except asyncio.QueueFull:
        if item is None:
            # The end of the stream must arrive: make room for it.
            queue.get_nowait()
            queue.put_nowait(None)
        else:
            logger.debug("A subscriber fell behind; an event was dropped")


class _Messages:
    """One subscription's messages, until the bus closes. An iterator, not
    an async generator: a wait that times out or is cancelled cancels only
    that wait, where a generator would be finalized with it."""

    def __init__(self, queue: "asyncio.Queue[Optional[str]]") -> None:
        self._queue = queue
        self._ended = False

    def __aiter__(self) -> "_Messages":
        return self

    async def __anext__(self) -> str:
        if self._ended:
            raise StopAsyncIteration
        item = await self._queue.get()
        if item is None:
            self._ended = True
            raise StopAsyncIteration
        return item


# The worker's bus. In-process until ``start_subscription_bus`` finds a
# Valkey; code outside a lifespan (tests, scripts) gets the in-process one.
_bus = SubscriptionBus()


def subscription_bus() -> SubscriptionBus:
    return _bus


async def start_subscription_bus() -> SubscriptionBus:
    """Connect the worker's bus: Valkey when one is configured and answers,
    else in-process. Never raises."""
    global _bus
    url = configured_valkey_url()
    bus: Optional[SubscriptionBus] = None
    if url:
        bus = await _valkey_bus(url)
    if bus is None:
        bus = SubscriptionBus()
        if not url:
            logger.warning(
                "GraphQL subscriptions use the in-process bus: events reach "
                "subscribers on this worker only (no DATABASE_MEMORY_URL, "
                "VALKEY_URI or VALKEY_URL)"
            )
    await bus.connect()
    _bus = bus
    return bus


async def stop_subscription_bus(bus: Optional[SubscriptionBus] = None) -> None:
    """Disconnect ``bus`` (the one a lifespan started; by default the
    worker's current one). The worker's bus is replaced only when it is that
    one: a process serving two apps (test servers do) keeps the other's."""
    global _bus
    if bus is None:
        bus = _bus
    if _bus is bus:
        _bus = SubscriptionBus()
    await bus.close()


async def _valkey_bus(url: str) -> Optional[SubscriptionBus]:
    """A bus over Valkey at ``url``, or ``None`` (logged) when it cannot be
    used; nothing it opened is left open."""
    transport = None
    try:
        from zephyrex.extensions.database_memory.PRV_Valkey import (
            PRV_Valkey,
            ValkeyConnectionStub,
        )

        stub = ValkeyConnectionStub(api_key=url)
        transport = PRV_Valkey.build_streams_transport(stub)
        client = PRV_Valkey.connect(stub)
        await asyncio.wait_for(client.ping(), timeout=PING_TIMEOUT_SECONDS)
        bus = SubscriptionBus(transport, client=lambda: PRV_Valkey.connect(stub))
        await asyncio.wait_for(bus.connect(), timeout=PING_TIMEOUT_SECONDS)
    except Exception as error:
        logger.error(
            f"GraphQL subscriptions: Valkey at {redacted(url)} is configured "
            f"but unusable ({type(error).__name__}: {error}); falling back to "
            "the in-process bus, which reaches this worker's subscribers only"
        )
        if transport is not None:
            try:
                await transport.close()
            except Exception as close_error:
                logger.debug(f"Closing the unusable Valkey transport: {close_error}")
        return None
    logger.info(f"GraphQL subscriptions use Valkey at {redacted(url)}")
    return bus
