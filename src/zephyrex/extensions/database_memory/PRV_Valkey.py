# SPDX-License-Identifier: AGPL-3.0-or-later
"""PRV_Valkey — concrete in-memory-store provider for the Valkey wire protocol.

Wraps the ``redis.asyncio`` client (the canonical Python implementation
of the Valkey/Redis wire protocol). Same client works against Valkey
itself (the FOSS continuation of Redis), Redis OSS (≤7.2), Redis Inc.'s
commercial distribution, KeyDB, DragonflyDB — anything that speaks the
Valkey/Redis wire protocol.

Per Item 19, this provider is reachable as a *root* instance for
framework-internal use (EventBus streams transport, inbound rate
limiter, distributed counter Redis backend) and as *team*/*user*
instances for application-level per-tenant Valkey usage.

Per Item 98, ``PRV_Valkey`` lives under the ``database_memory``
extension as one concrete provider in the in-memory-store protocol
family — alongside future ``PRV_Memcached``, ``PRV_DragonflyDB``,
``PRV_KeyDB``, ``PRV_Garnet`` siblings.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Awaitable, Callable, ClassVar, Dict, List, Optional

from zephyrex.extensions.database_memory.EXT_DatabaseMemory import (
    AbstractDatabaseMemoryProvider,
)
from zephyrex.extensions.database_memory.ValkeyHomeLoop import client_here
from zephyrex.extensions.ExternalErrors import (
    InvalidInputExternalError,
    PermanentExternalError,
)
from zephyrex.lib.Environment import env
from zephyrex.logic.BLL_Providers import ROOT_INSTANCE_SCOPE

_logger = logging.getLogger(__name__)

# Where an instance with no URL of its own connects.


VALKEY_SCHEMES = ("redis", "rediss")
DEFAULT_VALKEY_PORT = 6379


def _off_the_server_network(url: str) -> str:
    """``url`` once the SSRF guard lets its host and port through: a
    network Valkey URL (``redis://`` or ``rediss://``) to a host outside the
    server's own and private networks. Anything else (a unix socket, another
    scheme, no host) is refused."""
    from urllib.parse import urlparse

    from zephyrex.lib.ProviderHTTPClient import refuse_statically

    parsed = urlparse(url)
    if parsed.scheme not in VALKEY_SCHEMES or not parsed.hostname:
        raise InvalidInputExternalError(
            "A user's or team's Valkey URL must be redis:// or rediss:// to a host"
        )
    host = parsed.hostname
    bracketed = f"[{host}]" if ":" in host else host
    # The guard reads http(s) URLs; only the host and port are checked here
    # (the URL's own credentials are not part of where it goes), and only
    # what needs no lookup: the addresses the host resolves to are checked
    # at connect (_pinned_connection), so a name cannot answer this check
    # one address and the connection another.
    try:
        refuse_statically(f"http://{bracketed}:{parsed.port or DEFAULT_VALKEY_PORT}")
    except ValueError as exc:
        raise InvalidInputExternalError(str(exc)) from exc
    return url


def _pinned_connection(base: Any) -> Any:
    """``base`` (redis-py's asyncio ``Connection`` or ``SSLConnection``)
    connecting only to a checked address of its host, each tried in turn;
    TLS still names the host, so the certificate is verified against it."""
    from zephyrex.lib.ProviderHTTPClient import checked_addresses_async

    class Pinned(base):
        _address: Any = None

        def _connection_arguments(self) -> Any:
            arguments = dict(super()._connection_arguments())
            if self._address is not None:
                arguments["host"] = self._address
                if arguments.get("ssl"):
                    arguments["server_hostname"] = self.host
            return arguments

        async def _connect(self) -> None:
            addresses = await checked_addresses_async(self.host, self.port)
            failure: OSError = ConnectionError(f"{self.host!r} resolved to no address")
            # None: the host as given (unchecked by the guard's own rule);
            # an empty check connects nowhere.
            candidates: List[Optional[str]] = (
                [None] if addresses is None else list(addresses)
            )
            for address in candidates:
                self._address = address
                try:
                    await super()._connect()
                    return
                except OSError as exc:
                    failure = exc
            raise failure

    Pinned.__name__ = f"Pinned{base.__name__}"
    return Pinned


class ValkeyConnectionStub:
    """Minimal stand-in for ProviderInstanceModel when connecting by URI:
    the server's own connection, so root-scoped (it may default to the
    environment)."""

    scope = ROOT_INSTANCE_SCOPE

    def __init__(self, api_key: str | None = None):
        self.api_key = api_key


class PRV_Valkey(AbstractDatabaseMemoryProvider):
    """Concrete Valkey/Redis-protocol provider.

    Connections are managed through a per-instance pool. The pool is
    instantiated lazily on first use; subsequent calls reuse the same
    pool. ``close()`` on the bonded instance disposes the pool.
    """

    name: ClassVar[str] = "Valkey"
    friendly_name: ClassVar[str] = "Valkey (Redis-protocol)"
    description: ClassVar[str] = (
        "Valkey/Redis-protocol provider via redis-py asyncio client. "
        "Drop-in compatible with Valkey, Redis OSS (≤7.2), Redis Inc.'s "
        "commercial distribution, KeyDB, and DragonflyDB."
    )

    _connections: Dict[str, Any] = {}

    @classmethod
    def _resolve_url(cls, instance: Any) -> str:
        """Pick the connection URL from the instance's `api_key` (the
        canonical credentials slot per `ProviderInstanceModel`) or, for
        the operator's instances only (``reads_environment``), from the
        env var. ``DATABASE_MEMORY_URL`` is the canonical
        protocol-family env name; ``VALKEY_URL`` is honored as a
        provider-specific fallback so deployments that pre-dated the
        Item 98 rename keep working without a config edit. With no URL
        anywhere there is no Valkey: never a default of the server's own
        localhost."""
        url = getattr(instance, "api_key", None)
        if not cls.reads_environment(instance):
            # A user's or team's instance: its own URL, to a host off the
            # server's own network. The localhost default, or a URL naming
            # 127.0.0.1, was the server's own Valkey.
            if not url:
                raise InvalidInputExternalError(
                    "A user's or team's Valkey instance needs its own URL"
                )
            return _off_the_server_network(str(url))
        if not url:
            url = env("DATABASE_MEMORY_URL") or env("VALKEY_URI") or env("VALKEY_URL")
        if not url:
            # No URL, no Valkey: never the server's localhost by default.
            raise PermanentExternalError(
                "No Valkey is configured: set DATABASE_MEMORY_URL (or "
                "VALKEY_URI / VALKEY_URL) or give the instance its own URL"
            )
        return str(url)

    @classmethod
    def connect(cls, instance: Any) -> Any:
        """Return a connected async Valkey client for ``instance``.

        Lazy-imports `redis.asyncio` so the extension loads cleanly when
        the package is uninstalled (the dependency manager will install
        it before the extension is exercised at runtime).
        """
        url = cls._resolve_url(instance)
        if url in cls._connections:
            return cls._connections[url]
        try:
            from redis import asyncio as redis_asyncio
        except ImportError as exc:
            raise RuntimeError(
                "PRV_Valkey requires the `redis>=4.5.4` package on the "
                "Python path. The DatabaseMemory extension declares the "
                "dependency; install missing dependencies via the "
                "framework's dependency manager."
            ) from exc
        options: Dict[str, Any] = {}
        if not cls.reads_environment(instance):
            # A user's or team's server: connected at checked addresses.
            from redis.asyncio.connection import Connection, SSLConnection

            secure = url.startswith("rediss://")
            options["connection_class"] = _pinned_connection(
                SSLConnection if secure else Connection
            )
        client = redis_asyncio.from_url(url, decode_responses=False, **options)
        cls._connections[url] = client
        return client

    @classmethod
    async def close(cls, instance: Any) -> None:
        """Dispose the connection pool for ``instance``'s URL.

        Idempotent — repeated calls are no-ops after the first.
        """
        url = cls._resolve_url(instance)
        client = cls._connections.pop(url, None)
        if client is None:
            return
        try:
            await client.close()
        except Exception as exc:  # noqa: BLE001
            _logger.warning("PRV_Valkey close failed for %s: %s", url, exc)

    @classmethod
    def build_streams_transport(
        cls, instance: Any, consumer_group: str = "zephyrex"
    ) -> Any:
        """Return a `BrokerTransport` over Valkey Streams.

        The transport conforms to the EventBus's `BrokerTransport`
        contract (`send` / `subscribe` / `close`); the EventBus delegates
        every wire-level operation to it.

        Each topic maps to a stream key; a consumer group on the topic
        provides at-least-once delivery across consumer replicas.
        Producer side uses ``XADD``; consumer side uses ``XREADGROUP``
        in a loop with explicit ack on each handler success.
        """
        return _ValkeyStreamsTransport(
            provider=cls,
            instance=instance,
            consumer_group=consumer_group,
        )


# Pub/sub channels for broadcast events are the topic under this prefix, so
# they never collide with a stream key of the same topic.
BROADCAST_PREFIX = "broadcast:"


class _ValkeyStreamsTransport:
    """Concrete `BrokerTransport` backed by `PRV_Valkey`.

    Implements the same contract as `zephyrex.logic.EventBus.BrokerTransport`
    but lives in the extension to keep the redis-py dependency out of
    the framework's core. The EventBus consumes this transport
    structurally (duck-typed against the ABC).
    """

    def __init__(
        self,
        provider: type,
        instance: Any,
        consumer_group: str,
    ) -> None:
        self._provider = provider
        self._instance = instance
        self._group = consumer_group
        self._consumer_tasks: List[asyncio.Task] = []
        self._closed = False

    async def _client(self) -> Any:
        return self._provider.connect(self._instance)  # type: ignore[attr-defined]

    async def send(self, topic: str, payload: bytes) -> None:
        if self._closed:
            raise RuntimeError("Valkey streams transport is closed")
        # Off the client's home loop (a publish bridged from sync code) a
        # one-off client is used and closed: rpg-ai dev, 2026-12-14.
        async with client_here(await self._client()) as client:
            await client.xadd(topic, {"data": payload})

    async def subscribe(
        self, topic: str, handler: Callable[[bytes], Awaitable[None]]
    ) -> None:
        if self._closed:
            raise RuntimeError("Valkey streams transport is closed")
        client = await self._client()
        # Idempotent group create — `BUSYGROUP` is fine.
        try:
            await client.xgroup_create(topic, self._group, id="0", mkstream=True)
        except Exception:  # noqa: BLE001
            pass

        async def _consume() -> None:
            consumer_name = f"consumer-{id(handler)}"
            try:
                while not self._closed:
                    resp = await client.xreadgroup(
                        self._group,
                        consumer_name,
                        {topic: ">"},
                        count=10,
                        block=1000,
                    )
                    if not resp:
                        continue
                    for _stream, messages in resp:
                        for msg_id, fields in messages:
                            payload = (
                                fields.get(b"data")
                                if isinstance(fields, dict)
                                else None
                            )
                            if payload is None:
                                continue
                            try:
                                await handler(payload)
                            except Exception as exc:  # noqa: BLE001
                                _logger.error(
                                    "Valkey streams handler error on %s: %s",
                                    topic,
                                    exc,
                                )
                            try:
                                await client.xack(topic, self._group, msg_id)
                            except Exception:  # noqa: BLE001
                                pass
            except asyncio.CancelledError:
                raise

        self._consumer_tasks.append(asyncio.create_task(_consume()))

    async def broadcast(self, topic: str, payload: bytes) -> None:
        """Every process's ``subscribe_broadcast`` receives it: Valkey pub/sub,
        not the stream's consumer group, which hands each entry to one
        consumer. Pub/sub keeps nothing for a process that isn't listening;
        a live stream that needs catch-up keeps its own log (rooms)."""
        if self._closed:
            raise RuntimeError("Valkey streams transport is closed")
        async with client_here(await self._client()) as client:
            await client.publish(f"{BROADCAST_PREFIX}{topic}", payload)

    async def subscribe_broadcast(
        self, topic: str, handler: Callable[[bytes], Awaitable[None]]
    ) -> None:
        if self._closed:
            raise RuntimeError("Valkey streams transport is closed")
        client = await self._client()
        pubsub = client.pubsub()
        await pubsub.subscribe(f"{BROADCAST_PREFIX}{topic}")

        async def _listen() -> None:
            try:
                while not self._closed:
                    message = await pubsub.get_message(
                        ignore_subscribe_messages=True, timeout=1.0
                    )
                    if message is None or message.get("type") != "message":
                        continue
                    try:
                        await handler(message["data"])
                    except Exception as exc:  # noqa: BLE001
                        _logger.error(
                            "Valkey broadcast handler error on %s: %s", topic, exc
                        )
            except asyncio.CancelledError:
                raise
            finally:
                try:
                    await pubsub.aclose()
                except Exception:  # noqa: BLE001
                    pass

        self._consumer_tasks.append(asyncio.create_task(_listen()))

    async def close(self) -> None:
        self._closed = True
        for task in self._consumer_tasks:
            task.cancel()
        for task in self._consumer_tasks:
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        self._consumer_tasks.clear()
        await self._provider.close(self._instance)  # type: ignore[attr-defined]
