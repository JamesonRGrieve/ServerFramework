# SPDX-License-Identifier: AGPL-3.0-or-later
"""DatabaseMemory extension — in-memory data store family (Valkey, Redis, Memcached, KeyDB, DragonflyDB, Garnet).

Owns the framework's connection management for **any in-memory data store
backend**, regardless of wire protocol. The extension is named for the
*protocol family* ("database_memory") not for any specific concrete
product, so that Memcached, Valkey, KeyDB, DragonflyDB, and Garnet land
as siblings under one extension rather than each forking the namespace.

This restores parity with the existing ``database`` extension shape:
``EXT_Database`` is the SQL protocol family, with ``PRV_SQLite``,
``PRV_InfluxDB``, etc. as concrete providers underneath. ``EXT_DatabaseMemory``
follows the same rule for in-memory stores.

Provider abilities (the canonical contract — concrete providers may
declare a subset via the ``Capability`` flag mechanism if their backend
does not implement every ability):

    - ``key_value``: GET/SET/DEL/EXPIRE
    - ``streams``: XADD/XREADGROUP/XACK (consumer groups)
    - ``pubsub``: PUBLISH/SUBSCRIBE
    - ``counter``: INCRBY/DECRBY (atomic)

Other framework layers — the cross-process EventBus streams transport
(Item 42), the multi-process inbound rate-limit counter (Item 71), the
``DistributedCounter`` Redis backend (Item 69) — consume this extension's
bonded provider instead of importing a backend-specific SDK directly.
The ``BrokerTransport`` for the EventBus's streams-shape adapter is
built via :meth:`AbstractDatabaseMemoryProvider.build_streams_transport`.
"""

from __future__ import annotations

from typing import Any, ClassVar, Dict, List, Optional, Set, Type

from zephyrex.extensions.AbstractExtensionProvider import (
    AbstractStaticExtension,
    AbstractStaticProvider,
)
from zephyrex.lib.Dependencies import Dependencies, PIP_Dependency

VALKEY_URL_VARIABLES = ("DATABASE_MEMORY_URL", "VALKEY_URI", "VALKEY_URL")


def valkey_url_configured() -> bool:
    """Whether the operator named a Valkey, in any of the names
    PRV_Valkey reads."""
    from zephyrex.lib.Environment import env

    return any((env(name) or "").strip() for name in VALKEY_URL_VARIABLES)


class AbstractDatabaseMemoryProvider(AbstractStaticProvider):
    """Abstract base class for in-memory data store providers.

    Concrete providers (``PRV_Valkey``, the future ``PRV_Memcached``,
    ``PRV_DragonflyDB``, ``PRV_KeyDB``, ``PRV_Garnet``, etc.) inherit
    from this and implement the ``connect()`` / ``build_streams_transport()``
    contract.

    Per Item 19 the framework's system-internal callers reach this
    provider via ``EXT_DatabaseMemory.get_root_instance()`` (a
    root-scoped provider instance); user-context callers can attach
    team-scoped or user-scoped instances when an application needs
    per-tenant in-memory databases (e.g., per-team session stores).
    The default deployment uses one root instance for all
    framework-internal usage.
    """

    extension: ClassVar[Optional[Type[AbstractStaticExtension]]] = None

    name: ClassVar[str] = ""
    friendly_name: ClassVar[str] = ""
    description: ClassVar[str] = ""

    _abilities: ClassVar[Set[str]] = {
        "key_value",
        "streams",
        "pubsub",
        "counter",
    }

    _env: ClassVar[Dict[str, Any]] = {
        # No default: no URL means no Valkey (a default here would win over
        # VALKEY_URI / VALKEY_URL in PRV_Valkey's read order).
        "DATABASE_MEMORY_URL": "",
        "DATABASE_MEMORY_USERNAME": "",
        "DATABASE_MEMORY_PASSWORD": "",
        "DATABASE_MEMORY_TLS": "false",
    }

    @classmethod
    def connect(cls, instance: Any) -> Any:
        """Return a connected async client for ``instance``.

        Subclasses override to wire the client of their choice. ``instance``
        is a ``ProviderInstanceModel`` whose ``api_key`` field carries the
        connection URL when present; otherwise the deployment-level env
        var (``DATABASE_MEMORY_URL`` for protocol-family default, or a
        provider-specific override) is consulted.
        """
        raise NotImplementedError

    @classmethod
    def build_streams_transport(
        cls, instance: Any, consumer_group: str = "zephyrex"
    ) -> Any:
        """Return a ``BrokerTransport`` over the backend's streams primitive.

        Subclasses construct their backend-specific transport. The
        framework's EventBus consumes whatever shape this returns via
        the ``BrokerTransport`` ABC contract (``send`` / ``subscribe`` /
        ``close``). See ``logic/EventBus.py``. Backends that lack a
        streams primitive (e.g., classic Memcached) raise
        ``NotImplementedError`` from this method; the EventBus then
        cannot bind to that backend, but the rest of the abilities
        (``key_value``, ``counter``) remain usable.
        """
        raise NotImplementedError


class EXT_DatabaseMemory(AbstractStaticExtension):
    """DatabaseMemory extension — in-memory data store family.

    Exposes in-memory-store abilities to the framework and to other
    extensions. Owns connection-pool lifecycle so every consumer
    (EventBus, rate-limiter, cache) shares one set of connections per
    provider instance.

    Naming policy: the extension is named "database_memory" — the
    protocol family — to mirror the existing ``database`` extension's
    SQL-family naming. The concrete in-memory backends (Valkey, Redis,
    Memcached, KeyDB, DragonflyDB, Garnet) live underneath as siblings.
    """

    name: ClassVar[str] = "database_memory"
    friendly_name: ClassVar[str] = "Database (In-Memory)"
    version: ClassVar[str] = "1.0.0"
    description: ClassVar[str] = (
        "DatabaseMemory extension — in-memory data store family. Owns "
        "connection management for the framework's key-value, streams, "
        "pubsub, and counter abilities; consumed by the EventBus, the "
        "inbound rate limiter, and any application-level cache. "
        "Concrete backends ship as sibling providers (PRV_Valkey, the "
        "default reference implementation; PRV_Memcached, PRV_DragonflyDB, "
        "PRV_KeyDB, PRV_Garnet as future additions)."
    )

    _providers: ClassVar[List[Type]] = []

    _env: ClassVar[Dict[str, Any]] = {
        # No default: no URL means no Valkey (a default here would win over
        # VALKEY_URI / VALKEY_URL in PRV_Valkey's read order).
        "DATABASE_MEMORY_URL": "",
        "DATABASE_MEMORY_USERNAME": "",
        "DATABASE_MEMORY_PASSWORD": "",
        "DATABASE_MEMORY_TLS": "false",
    }

    _abilities: ClassVar[Set[str]] = {
        "key_value",
        "streams",
        "pubsub",
        "counter",
        "broker_transport",
    }

    dependencies = Dependencies(
        [
            PIP_Dependency(
                name="redis",
                friendly_name="redis-py (Valkey/Redis client)",
                optional=False,
                semver=">=4.5.4",
                reason=(
                    "Canonical Python client for the Valkey/Redis wire "
                    "protocol — the default concrete backend (PRV_Valkey). "
                    ">=4.2 ships the asyncio submodule used by the EventBus "
                    "streams transport. Memcached / DragonflyDB / KeyDB "
                    "providers declare their own client deps when they land."
                ),
            )
        ]
    )

    @classmethod
    def get_root_instance(cls) -> Any:
        """Return the root-scoped in-memory-store provider for system use.

        Per Item 19, root-scoped instances are framework-internal only —
        users cannot reach them via the user-context resolver. This is
        the entry point the EventBus and inbound rate limiter call to
        bond a connection. The default returns ``PRV_Valkey``; deployments
        that prefer a different in-memory backend override this method
        in a subclass or rebind the registry entry.
        """
        from zephyrex.extensions.database_memory.PRV_Valkey import PRV_Valkey

        return PRV_Valkey

    @classmethod
    def on_start(cls) -> None:
        """Say so when no Valkey URL is set: there is no localhost default
        any more (no URL, no Valkey), so a setup that relied on one would
        otherwise lose its Valkey backends without a word."""
        if not valkey_url_configured():
            import logging

            logging.getLogger(__name__).info(
                "database_memory loaded with no Valkey URL; the Valkey "
                "backends are off (set DATABASE_MEMORY_URL, VALKEY_URI or "
                "VALKEY_URL)"
            )

    @classmethod
    def wire_framework_backends(cls, client: Any) -> None:
        """Auto-wire Valkey-backed backends into every framework consumer.

        Called from ``build_app()`` lifespan when ``VALKEY_URI`` is set
        and the connection has been verified via ``ping()``. Installs:

        - Rate-limit counter (``InboundSecurity``)
        - Replay cache (``ReplayCache``)
        - Entity cache (``AbstractLogicManager``), for the configured
          tables only, unless ``VALKEY_ENTITY_CACHE`` is false
        - Response cache (``ResponseCache``)
        - EventBus streams transport (if still InMemory)
        """
        import logging

        _wire_logger = logging.getLogger(__name__)

        from zephyrex.extensions.database_memory.ValkeyRateLimitCounter import (
            ValkeyLockoutBackend,
            ValkeyRateLimitCounter,
        )
        from zephyrex.extensions.database_memory.ValkeyReplayCache import (
            ValkeyReplayCache,
        )
        from zephyrex.extensions.database_memory.ValkeyEntityCache import (
            ValkeyEntityCache,
        )
        from zephyrex.extensions.database_memory.ValkeyResponseCache import (
            ValkeyResponseCache,
        )

        from zephyrex.lib.InboundSecurity import (
            set_lockout_backend,
            set_rate_limit_counter,
        )
        from zephyrex.lib.ReplayCache import set_replay_cache
        from zephyrex.lib.ResponseCache import set_response_cache

        set_rate_limit_counter(ValkeyRateLimitCounter(client))
        _wire_logger.info("Valkey: rate-limit counter wired")

        set_lockout_backend(ValkeyLockoutBackend(client))
        _wire_logger.info("Valkey: lockout backend wired")

        set_replay_cache(ValkeyReplayCache(client))
        _wire_logger.info("Valkey: replay cache wired")

        from zephyrex.extensions.database_memory.ValkeyPoolSlots import (
            ValkeyPoolSlots,
        )
        from zephyrex.lib.PoolSlots import set_pool_slots

        set_pool_slots(ValkeyPoolSlots(client))
        _wire_logger.info("Valkey: pool slots wired")

        import asyncio

        from zephyrex.extensions.database_memory.ValkeyHomeLoop import set_home_loop

        # The async client belongs to the loop it was connected on; the
        # backends hand their calls back to it from the threadpool.
        try:
            set_home_loop(asyncio.get_running_loop())
        except RuntimeError:
            set_home_loop(None)

        from zephyrex.lib.Environment import env_bool
        from zephyrex.logic.AbstractLogicManager import REQUESTER_CACHE_TABLE

        if env_bool("VALKEY_ENTITY_CACHE", default=True):
            # Only these tables: every write to them goes through the BLL,
            # which refreshes the cached row. Any other table is left uncached.
            # Team, role and permission were listed here by singular names,
            # which match no table (upkeep goes by __tablename__), so they
            # never cached; they are not listed, so as not to switch on
            # caching that has never run. The requester entry is the name auth
            # and the logic managers read and write it by (REQUESTER_CACHE_TABLE).
            entity_cache = ValkeyEntityCache(client)
            entity_cache.configure_entity(
                REQUESTER_CACHE_TABLE, ttl=600, index_fields={"email"}
            )
            # Session validity markers: auth reads and writes "session" by
            # that literal name (enforce_not_revoked's cache), and revocation
            # invalidates it. 15 s bounds how long a revoked session can stay
            # honoured if Valkey's delete fails while its reads still work.
            entity_cache.configure_entity(
                "session", ttl=15, index_fields={"session_key"}
            )
            # Revocation tombstones (SF Identity writes one when a session's
            # invalidation fails; auth refuses while it stands). Unconfigured,
            # put would drop them and the check would never find one.
            entity_cache.configure_entity("session-revoked", ttl=45)

            from zephyrex.logic.AbstractLogicManager import set_entity_cache

            set_entity_cache(entity_cache)
            _wire_logger.info("Valkey: entity cache wired")
        else:
            _wire_logger.info("Valkey: entity cache off (VALKEY_ENTITY_CACHE)")

        set_response_cache(ValkeyResponseCache(client))
        _wire_logger.info("Valkey: response cache wired")

        from zephyrex.lib.DetachedStreams import set_detached_streams_client

        set_detached_streams_client(client)
        _wire_logger.info("Valkey: detached streams wired")

        from zephyrex.logic.EventBus import (
            InMemoryEventBus,
            RedisStreamsEventBus,
            get_event_bus,
            set_event_bus,
        )

        if isinstance(get_event_bus(), InMemoryEventBus):
            from zephyrex.extensions.database_memory.PRV_Valkey import (
                ValkeyConnectionStub,
            )

            _stub = ValkeyConnectionStub()
            transport = cls.get_root_instance().build_streams_transport(
                _stub, consumer_group="zephyrex"
            )
            replaced = set_event_bus(RedisStreamsEventBus(transport=transport))
            # The in-memory bus it replaced is ours to close: its followers
            # have moved, and anything else still subscribed there is dropped.
            if isinstance(replaced, InMemoryEventBus):
                replaced.close_now()
            _wire_logger.info("Valkey: EventBus streams transport wired")
