# SPDX-License-Identifier: AGPL-3.0-or-later
"""The bus GraphQL subscription events travel on.

With a Valkey configured (``DATABASE_MEMORY_URL``, else ``VALKEY_URI``, else
``VALKEY_URL``: the resolution ``PRV_Valkey`` uses; no URL means no Valkey),
events go over the EventBus's Valkey transport, so a subscriber on one worker
hears an event published by another. Without one they stay in the process,
reaching that worker's subscribers only.

A worker listens on one Valkey pub/sub topic and fans events out to its own
subscribers by channel, so it holds one connection, not one per model.
Events name a row by id only; each subscriber re-reads it as itself.

The bus is started in the app's lifespan and stopped on shutdown. A Valkey
that is configured but does not answer at startup does not take the app
down: the error is logged and the worker falls back to the in-process bus.
"""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Dict, Optional, Set
from urllib.parse import urlsplit

from zephyrex.lib.Environment import env
from zephyrex.lib.Logging import logger

TOPIC = "graphql.events"
PING_TIMEOUT_SECONDS = 5.0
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


class SubscriptionBus:
    """Publish ``(channel, message)`` and subscribe to a channel's messages.

    ``transport`` is a ``BrokerTransport`` (``broadcast`` /
    ``subscribe_broadcast`` / ``close``) reaching every worker, or ``None``
    for the in-process bus.
    """

    def __init__(self, transport: Any = None) -> None:
        self.transport = transport
        self._subscribers: Dict[str, Set["asyncio.Queue[Optional[str]]"]] = {}
        self._closed = False
        self._connected = False

    @property
    def shared(self) -> bool:
        """Whether events reach every worker (Valkey), not this one only."""
        return self.transport is not None

    async def connect(self) -> None:
        """Start listening; for Valkey, on the one topic every worker shares.
        Idempotent: listening twice would deliver every event twice."""
        if self._connected:
            return
        if self.transport is not None:
            await self.transport.subscribe_broadcast(TOPIC, self._receive)
        self._connected = True

    async def close(self) -> None:
        """Stop listening, release the transport and end every subscription."""
        self._closed = True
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
            await self.transport.broadcast(TOPIC, envelope.encode())
        else:
            self._deliver(channel, message)

    @asynccontextmanager
    async def subscribe(self, channel: str) -> AsyncIterator[AsyncIterator[str]]:
        queue: "asyncio.Queue[Optional[str]]" = asyncio.Queue(maxsize=QUEUE_LIMIT)
        self._subscribers.setdefault(channel, set()).add(queue)
        try:
            yield _drain(queue)
        finally:
            queues = self._subscribers.get(channel)
            if queues is not None:
                queues.discard(queue)
                if not queues:
                    del self._subscribers[channel]

    def subscribed(self, channel: str) -> bool:
        return bool(self._subscribers.get(channel))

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


async def _drain(queue: "asyncio.Queue[Optional[str]]") -> AsyncIterator[str]:
    while True:
        item = await queue.get()
        if item is None:
            return
        yield item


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


async def stop_subscription_bus() -> None:
    """Disconnect the worker's bus; the next ``start`` builds a new one."""
    global _bus
    bus, _bus = _bus, SubscriptionBus()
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
        bus = SubscriptionBus(transport)
        await bus.connect()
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
