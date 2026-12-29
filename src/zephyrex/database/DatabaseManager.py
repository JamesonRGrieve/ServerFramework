# SPDX-License-Identifier: AGPL-3.0-or-later
"""
Database manager with parent/worker process separation and thread-safe session handling.
Provides automatic transaction management with commit-on-success and rollback-on-exception.
Consolidated database configuration and declarative base management.
"""

import importlib.util
import os
import tempfile
import threading
from contextlib import asynccontextmanager, contextmanager
from enum import Enum
from os import makedirs, path
from threading import local
from typing import Any, AsyncGenerator, Dict, Generator, Iterator, List, Optional, Tuple
from weakref import WeakSet

from sqlalchemy import UUID, String, create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import Session, declarative_base, sessionmaker

from zephyrex.database.LazyBegin import lazy_begin_engine
from zephyrex.database.PoolMonitor import PoolMonitor
from zephyrex.database.PoolPing import (
    PING_IDLE_SECONDS_DEFAULT,
    apply_ping_policy,
    ping_idle_connections,
    ping_idle_seconds,
)
from zephyrex.database.ReadReplica import (
    ReplicaPool,
    mark_primary_write_seen,
    should_route_to_replica,
)
from zephyrex.database.SlowQueries import SlowQueries, time_checkouts
from zephyrex.database.UnitOfWork import (
    ROLLBACK_SCOPE_INFO as ROLLBACK_SCOPE_INFO,
    RollbackScope as RollbackScope,
    UnitOfWork,
    current_unit,
    pop_unit,
    push_unit,
)
from zephyrex.lib.Environment import env
from zephyrex.lib.Logging import logger

Operation = Enum("Operation", ["CREATE", "READ", "UPDATE", "DELETE"])

_WORKER_NOT_INITIALIZED = "Session factory not initialized; call init_worker() first"


def _redact_db_uri(uri: Optional[str]) -> str:
    """Strip credentials from a SQLAlchemy URI before it reaches a log line.

    Postgres/MySQL/MariaDB/MSSQL URIs embed ``user:password@host``. Logging
    the URI as-is leaks the password to stdout/aggregators. SQLite paths and
    in-memory URIs are returned verbatim because they carry no secret.
    """
    if not uri:
        return ""
    try:
        from urllib.parse import urlparse, urlunparse

        parsed = urlparse(uri)
        if parsed.password is None and parsed.username is None:
            return uri
        host = parsed.hostname or ""
        if parsed.port:
            host = f"{host}:{parsed.port}"
        userinfo = ""
        if parsed.username:
            userinfo = f"{parsed.username}:***@"
        netloc = f"{userinfo}{host}"
        return urlunparse(parsed._replace(netloc=netloc))
    except Exception:
        # Defensive: any parser error must not leak the original URI either.
        return "<redacted>"


def setup_sqlite_for_regex(engine):
    """
    Register the REGEXP function with SQLite.
    This should be called after creating the SQLite engine.
    """
    import re

    def regexp(expr, item):
        if item is None:
            return False
        if len(expr) > 200:
            return False
        try:
            reg = re.compile(expr)
        except re.error:
            return False
        try:
            import signal

            def _timeout_handler(signum, frame):
                raise TimeoutError

            old = signal.signal(signal.SIGALRM, _timeout_handler)
            signal.alarm(1)
            try:
                result = reg.search(item) is not None
            finally:
                signal.alarm(0)
                signal.signal(signal.SIGALRM, old)
            return result
        except (TimeoutError, Exception):
            return False

    # Register the function will be done on individual connections

    # For SQLAlchemy, we need to register it with the engine's connect event
    @event.listens_for(engine, "connect")
    def do_connect(dbapi_connection, connection_record):
        dbapi_connection.create_function("REGEXP", 2, regexp)


def setup_sqlite_for_concurrency(engine):
    """
    Configure SQLite for better concurrent access.
    Sets up WAL mode, busy timeout, and other optimizations.
    """

    @event.listens_for(engine, "connect")
    def do_connect(dbapi_connection, connection_record):
        cursor = dbapi_connection.cursor()
        try:
            # Enable WAL mode for better concurrent access
            cursor.execute("PRAGMA journal_mode=WAL")
            # Set busy timeout to 30 seconds (30000 ms)
            cursor.execute("PRAGMA busy_timeout=30000")
            # Optimize synchronous mode for WAL
            cursor.execute("PRAGMA synchronous=NORMAL")
            # Enable foreign key constraints
            cursor.execute("PRAGMA foreign_keys=ON")
            # Optimize cache size (negative value = KB)
            cursor.execute("PRAGMA cache_size=-64000")  # 64MB cache
        except Exception as e:
            logger.warning(f"Failed to set SQLite pragmas: {e}")
        finally:
            cursor.close()

    @event.listens_for(engine, "checkout")
    def _fresh_read_snapshot(dbapi_connection, connection_record, connection_proxy):
        # WAL readers see a snapshot fixed at the start of their read
        # transaction. A pooled connection can carry a read transaction — and
        # thus a stale snapshot — from prior use, so a security-critical read
        # (e.g. session-revocation enforcement) can intermittently miss a
        # just-committed write: a read-your-writes violation that surfaces as an
        # xdist flake. Roll back on checkout so the next read opens a fresh
        # transaction against the latest committed WAL state. SQLite-only
        # (production is Postgres/MVCC, unaffected).
        try:
            dbapi_connection.rollback()
        except Exception:
            pass


def get_database_info(db_prefix: str = ""):
    """Get database configuration information.

    Args:
        db_prefix: Prefix to add to the original DATABASE_NAME (e.g., "test" or "test.payment")

    Returns:
        dict: A dictionary containing database configuration with keys:
            - type: Database type (one of SUPPORTED_DATABASE_TYPES)
            - name: Database name
            - url: Full database URL
            - file_path: Full path to database file (for SQLite only)
    """
    # Read directly from os.environ to support test environment patching
    db_type = os.getenv("DATABASE_TYPE") or env("DATABASE_TYPE")
    original_db_name = os.getenv("DATABASE_NAME") or env("DATABASE_NAME")

    # Apply prefix if provided, but prevent nesting
    if db_prefix:
        # Prevent prefix nesting by checking if the prefix is already applied
        if not original_db_name.startswith(f"{db_prefix}."):
            db_name = f"{db_prefix}.{original_db_name}"
        else:
            db_name = original_db_name
    else:
        db_name = original_db_name

    if db_type != "sqlite":
        # A server database: the URL takes the type's own scheme
        # (postgresql://, mysql://, ...), never another engine's.
        db_user = os.getenv("DATABASE_USER") or env("DATABASE_USER")
        db_pass = os.getenv("DATABASE_PASSWORD") or env("DATABASE_PASSWORD")
        db_host = os.getenv("DATABASE_HOST") or env("DATABASE_HOST")
        db_port = os.getenv("DATABASE_PORT") or env("DATABASE_PORT")
        db_ssl = os.getenv("DATABASE_SSL") or env("DATABASE_SSL")

        if str(db_host).startswith("/"):
            # A directory is a unix socket: the database is on this host, the
            # path goes in the query (libpq's and asyncpg's own form) and the
            # port names the socket file. libpq never uses TLS on a socket
            # (sslmode is accepted and has nothing to apply to), so a socket
            # skips TLS per query and per connect without lowering
            # DATABASE_SSL for anything that still dials TCP.
            login_uri = f"{db_user}:{db_pass}@/{db_name}?host={db_host}&port={db_port}"
            if db_ssl != "disable":
                login_uri += f"&sslmode={db_ssl}"
        elif db_ssl == "disable":
            login_uri = f"{db_user}:{db_pass}@{db_host}:{db_port}/{db_name}"
        else:
            login_uri = (
                f"{db_user}:{db_pass}@{db_host}:{db_port}/{db_name}?sslmode={db_ssl}"
            )

        db_url = _sync_driver_url(f"{db_type}://{login_uri}")
        return {"type": db_type, "name": db_name, "url": db_url, "file_path": None}
    else:
        # SQLite connection setup
        db_path = (
            os.getenv("DATABASE_PATH") or env("DATABASE_PATH")
            if os.getenv("DATABASE_PATH") or env("DATABASE_PATH")
            else tempfile.gettempdir()
        )

        # Normalize the database path
        db_path = os.path.abspath(db_path)

        # Create database filename with .db extension
        db_filename = f"{db_name}.db"
        db_file = os.path.join(db_path, db_filename)

        # Ensure path is absolute
        if not os.path.isabs(db_file):
            db_file = os.path.abspath(db_file)

        # SQLite URIs must always use forward slashes, even on Windows
        # Convert any backslashes to forward slashes for the URI
        db_file_uri = db_file.replace("\\", "/")

        # Create absolute URI for SQLite
        db_url = f"sqlite:///{db_file_uri}"

        # Ensure the parent directory exists
        db_dir = path.dirname(path.abspath(db_file))
        try:
            if not path.exists(db_dir):
                makedirs(db_dir)
                logger.info(f"Created directory path: {db_dir}")
        except Exception as e:
            logger.error(f"Error creating directory path: {e}")
            raise

        # Check if the database file exists
        if not path.exists(db_file):
            try:
                # Create an empty file
                open(db_file, "a").close()
                logger.info(f"Created new SQLite database file: {db_file}")
            except Exception as e:
                logger.error(f"Error creating SQLite database file: {e}")
                raise

        return {"type": db_type, "name": db_name, "url": db_url, "file_path": db_file}


# ``Session.info`` key set on every session a rollback scope binds: its
# ``commit()`` only releases a savepoint, though the Session still fires
# ``after_commit``, so a listener that announces commits (GraphQL
# subscription events) skips sessions carrying it, as the hook layer
# skips AFTER hooks inside a scope. Defined with the units of work
# (zephyrex.database.UnitOfWork) and re-exported here.


# How long dispose_all waits for an async pool to close from inside a
# running event loop before it drops the pool instead.
_ASYNC_DISPOSE_TIMEOUT = 10.0


def _dispose_async_engine(async_engine: AsyncEngine) -> None:
    """Dispose ``async_engine``'s pool from synchronous code, closing its
    connections.

    ``AsyncEngine`` has no synchronous dispose: ``dispose_all`` called a
    ``sync_dispose`` that does not exist, the ``AttributeError`` was
    swallowed, and every async pool (with its open connections, files and,
    on aiosqlite, a thread per connection) outlived the app it belonged to.
    The pool is disposed on an event loop of its own: this thread's when
    none is running, else a short-lived thread's, as a running loop cannot
    run it here. Only dropping the pool there (``close=False``) left each
    aiosqlite connection's thread holding its SQLite file open (the suite's
    leak guard caught it, sf-cli-118)."""
    import asyncio
    import threading

    def dispose_on_a_loop_of_its_own() -> None:
        try:
            asyncio.run(async_engine.dispose())
        except Exception as exc:  # noqa: BLE001
            logger.debug("async engine dispose failed: %s", exc)

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        dispose_on_a_loop_of_its_own()
        return
    worker = threading.Thread(
        target=dispose_on_a_loop_of_its_own,
        name="zephyrex-async-dispose",
        daemon=True,
    )
    worker.start()
    worker.join(timeout=_ASYNC_DISPOSE_TIMEOUT)
    if worker.is_alive():
        logger.warning(
            "async engine dispose still running after %ss; dropping the pool",
            _ASYNC_DISPOSE_TIMEOUT,
        )
        try:
            async_engine.sync_engine.dispose(close=False)
        except Exception as exc:  # noqa: BLE001
            logger.debug("async engine dispose failed: %s", exc)


SUPPORTED_DATABASE_TYPES = ("sqlite", "postgresql", "mysql", "mariadb", "mssql")

# The drivers a server DATABASE_TYPE's sync and async URLs load, as
# (import name, package to install). SQLAlchemy picks the sync driver from
# the bare scheme; _sync_to_async_url names the async one.
_SERVER_DRIVERS: Dict[str, Tuple[Tuple[str, str], ...]] = {
    "postgresql": (("psycopg", "psycopg"), ("asyncpg", "asyncpg")),
    "mysql": (("MySQLdb", "mysqlclient"), ("aiomysql", "aiomysql")),
    "mariadb": (("MySQLdb", "mysqlclient"), ("aiomysql", "aiomysql")),
    "mssql": (("pyodbc", "pyodbc"), ("aioodbc", "aioodbc")),
}


def require_database_type(database_type: str) -> None:
    """Refuse at startup a DATABASE_TYPE the server cannot run on: one it
    does not know, or a server database whose drivers are not installed
    (the requirement is named, so the failure says what to install rather
    than surfacing later as an import error inside a connection)."""
    if database_type not in SUPPORTED_DATABASE_TYPES:
        raise ValueError(f"Unsupported database type: {database_type}")
    missing = [
        package
        for module, package in _SERVER_DRIVERS.get(database_type, ())
        if importlib.util.find_spec(module) is None
    ]
    if missing:
        raise ValueError(
            f"DATABASE_TYPE={database_type} is not supported: no driver "
            f"installed (missing {', '.join(missing)})"
        )


# A bare postgresql:// makes SQLAlchemy load psycopg2, which the postgresql
# extra does not install; it installs psycopg (v3) for sync and asyncpg for
# async. Every sync Postgres URL the server builds or is given names psycopg.
_SYNC_DRIVER_SCHEMES = (("postgresql://", "postgresql+psycopg://"),)


def _sync_driver_url(url: str) -> str:
    """``url`` with the sync driver the server installs named in its scheme."""
    for bare, explicit in _SYNC_DRIVER_SCHEMES:
        if url.startswith(bare):
            return explicit + url[len(bare) :]
    return url


def _sync_to_async_url(sync_url: str) -> str:
    """Convert a synchronous SQLAlchemy database URL to its async equivalent.

    Handles all supported database backends:
      - sqlite     -> sqlite+aiosqlite
      - postgresql -> postgresql+asyncpg
      - mysql      -> mysql+aiomysql
      - mariadb    -> mariadb+aiomysql
      - mssql      -> mssql+aioodbc

    If the URL does not match a known sync scheme, it is returned unchanged.
    """
    _SYNC_TO_ASYNC_SCHEMES = (
        ("sqlite://", "sqlite+aiosqlite://"),
        ("postgresql+psycopg://", "postgresql+asyncpg://"),
        ("postgresql://", "postgresql+asyncpg://"),
        ("mysql://", "mysql+aiomysql://"),
        ("mariadb://", "mariadb+aiomysql://"),
        ("mssql://", "mssql+aioodbc://"),
    )
    for sync_scheme, async_scheme in _SYNC_TO_ASYNC_SCHEMES:
        if sync_url.startswith(sync_scheme):
            async_url = sync_url.replace(sync_scheme, async_scheme, 1)
            if async_scheme == "postgresql+asyncpg://":
                async_url = _asyncpg_ssl(async_url)
            return async_url
    return sync_url


def _asyncpg_ssl(url: str) -> str:
    """``url`` with libpq's ``sslmode`` renamed to asyncpg's ``ssl``.

    SQLAlchemy hands every query parameter to ``asyncpg.connect`` as a
    keyword, and asyncpg takes the same modes (disable ... verify-full) as
    ``ssl``: given ``sslmode`` it raises TypeError, so an async engine on a
    TLS database could not connect at all."""
    from sqlalchemy.engine import make_url

    parsed = make_url(url)
    if "sslmode" not in parsed.query:
        return url
    mode = parsed.query["sslmode"]
    parsed = parsed.difference_update_query(["sslmode"]).update_query_dict(
        {"ssl": mode}
    )
    return parsed.render_as_string(hide_password=False)


class DatabaseManager:
    """
    Thread-safe database manager with parent/worker process separation.
    Engine configuration happens in parent process, sessions in workers.
    Provides automatic transaction management and isolated declarative bases.
    """

    _instance = None
    _lock = threading.Lock()

    def __init__(self, db_prefix: str = "", test_connection: bool = False):
        # Engine configurations (set in parent process)
        self.engine_config: Optional[dict] = None
        self.async_engine_config: Optional[dict] = None
        self._setup_engine: Optional[Engine] = None
        self.db_prefix: str = ""

        # Worker-specific attributes (initialized per worker)
        self.engine: Optional[Engine] = None
        self.async_engine: Optional[AsyncEngine] = None
        self._session_factory: Optional[sessionmaker] = None
        self._async_session_factory: Optional[async_sessionmaker] = None
        self._worker_initialized = False
        # The worker's pools, watched (zephyrex.database.PoolMonitor).
        self.pool_monitor: Optional[PoolMonitor] = None
        self.rollback: Optional[RollbackScope] = None

        # Item 54 — read-replica routing state.
        # Replica engines and session factories are keyed by URL. The
        # `_replica_pool` (from `database/ReadReplica.py`) drives selection
        # via round-robin with health gating. `replica_urls` is parsed at
        # engine-config time from `DB_REPLICA_URLS`; an empty list disables
        # replica routing entirely (every read still binds primary).
        self.replica_urls: List[str] = []
        self._replica_pool: Optional[ReplicaPool] = None  # populated in init_worker
        self._replica_engines: Dict[str, Engine] = {}
        self._replica_session_factories: Dict[str, sessionmaker] = {}
        self._replica_async_engines: Dict[str, AsyncEngine] = {}
        self._replica_async_session_factories: Dict[str, async_sessionmaker] = {}

        # Database-specific declarative base and metadata
        self._base = None
        self._database_type = None
        self._database_name = None
        self._database_uri = None
        self._pk_type = None
        # DATABASE_POOL_PING_IDLE_SECONDS (zephyrex.database.PoolPing).
        self._ping_idle_seconds = PING_IDLE_SECONDS_DEFAULT

        # Thread-local storage for session management
        self._thread_local = local()

        # Track active sessions for cleanup (thread-safe)
        self._active_sessions = WeakSet()  # type: ignore[var-annotated]
        self._sessions_lock = threading.RLock()
        if db_prefix:
            self.init_engine_config(db_prefix, test_connection)
        else:
            self.init_engine_config()

    @classmethod
    def get_instance(cls, db_prefix: str = "") -> "DatabaseManager":
        """Get or create the singleton instance with thread-safe double-checked locking.

        Args:
            db_prefix: Optional database prefix. If not provided and running in pytest,
                      uses 'test.singleton' to avoid touching production database.
        """
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    # Use test prefix if running in pytest and no prefix provided
                    if not db_prefix and os.environ.get("PYTEST_CURRENT_TEST"):
                        db_prefix = "test.singleton"
                    cls._instance = cls(db_prefix)
        return cls._instance

    def init_engine_config(
        self, db_prefix: str = "", test_connection: bool = True
    ) -> None:
        """Initialize engine configuration in parent process.

        Args:
            db_prefix: Prefix to add to the original DATABASE_NAME (e.g., "test" or "test.payment")
            test_connection: Whether to test the database connection during initialization
        """
        logger.info("Initializing database engine configuration in parent process")

        self.db_prefix = db_prefix

        # Get database info with optional prefix
        db_info = get_database_info(db_prefix)
        database_uri = db_info["url"]
        database_type = db_info["type"]
        require_database_type(database_type)

        # Store database configuration
        self._database_type = database_type
        self._database_name = db_info["name"]
        self._database_uri = database_uri
        self._database_file_path = db_info.get(
            "file_path"
        )  # Store file path for migrations
        self._pk_type = String if database_type == "sqlite" else UUID  # type: ignore[assignment]

        if database_type == "sqlite":
            self.engine_config = {
                "url": database_uri,
                "connect_args": {
                    "check_same_thread": False,
                    "timeout": 30,  # 30 second timeout for database locks
                },
                "pool_recycle": 3600,
                # Increase pool size for tests
                "pool_size": 10,
                "max_overflow": 20,
            }
            self.async_engine_config = {
                "url": _sync_to_async_url(database_uri),
                "connect_args": {
                    "check_same_thread": False,
                    "timeout": 30,  # 30 second timeout for database locks
                },
                "pool_recycle": 3600,
                "pool_size": 10,
                "max_overflow": 20,
            }
        else:
            # The setup engine needs few connections; the worker pools are
            # sized from the server's limit once it can be read (below).
            self.engine_config = {
                "url": database_uri,
                "pool_size": 2,
                "max_overflow": 2,
                "pool_recycle": 3600,
            }
            self.async_engine_config = {
                "url": _sync_to_async_url(database_uri),
                "pool_size": 2,
                "max_overflow": 2,
                "pool_recycle": 3600,
            }

        # Item 54 — parse DB_REPLICA_URLS into the per-instance replica list.
        # Empty (default) means no replicas; reads always bind primary.
        # Each URL is a complete connection string of the same shape as
        # DATABASE_URI; per-replica engine/session-factory pairs are built
        # in init_worker().
        replica_env = os.getenv("DB_REPLICA_URLS") or env("DB_REPLICA_URLS") or ""
        self.replica_urls = [
            _sync_driver_url(u.strip()) for u in replica_env.split(",") if u.strip()
        ]

        self._ping_idle_seconds = ping_idle_seconds()
        for config in (self.engine_config, self.async_engine_config):
            apply_ping_policy(config, self._ping_idle_seconds)

        # Create setup engine for parent process initialization
        self._setup_engine = self._new_engine(self.engine_config)

        if database_type != "sqlite":
            from zephyrex.database.PoolSizing import size_pools

            plan = size_pools(self._setup_engine, database_type)
            for config in (self.engine_config, self.async_engine_config):
                config["pool_size"] = plan.pool_size
                config["max_overflow"] = plan.max_overflow

            # LIFO checkout and psycopg's prepare threshold keep a worker's
            # busiest connections warm (zephyrex.database.PoolReuse). The
            # setup engine above is built before this, as it was.
            from zephyrex.database.PoolReuse import apply_reuse_policy

            apply_reuse_policy(
                (self.engine_config, self.async_engine_config),
                database_type,
                sync_config=self.engine_config,
                async_config=self.async_engine_config,
            )
            time_checkouts(self.engine_config, self.async_engine_config)

        # Test the connection if requested
        if test_connection:
            try:
                connection = self._setup_engine.connect()
                connection.close()
                logger.info(
                    f"Successfully connected to database: {_redact_db_uri(database_uri)}"
                )
            except Exception as e:
                logger.error(
                    f"Error connecting to database "
                    f"({_redact_db_uri(database_uri)}): {e}"
                )
                raise e

    @property
    def Base(self):
        """Get the declarative base for this database instance."""
        if self._base is None:
            self._base = declarative_base()
        return self._base

    @property
    def DATABASE_TYPE(self):
        """Get the database type for this instance."""
        return self._database_type

    @property
    def DATABASE_NAME(self):
        """Get the database name for this instance."""
        return self._database_name

    @property
    def DATABASE_URI(self):
        """Get the database URI for this instance."""
        return self._database_uri

    @property
    def PK_TYPE(self):
        """Get the primary key type for this instance."""
        return self._pk_type

    def get_setup_engine(self) -> Engine:
        """Get the setup engine used for parent process initialization."""
        if not self._setup_engine:
            raise RuntimeError("Setup engine not initialized")
        return self._setup_engine

    def _new_engine(self, config: dict) -> Engine:
        """A sync engine from ``config``, with SQLite's REGEXP and
        concurrency settings and the idle-connection ping.

        Every engine leaves a statement's bound values out of its error
        messages and logs (``hide_parameters``): a failed write's exception
        text carried them as a bare tuple, which no key-based log scrubbing
        recognizes, so an IntegrityError on a credential, session or API-key
        write logged its hash or token in the clear."""
        engine = create_engine(**config, hide_parameters=True)
        if self._database_type == "sqlite":
            setup_sqlite_for_regex(engine)
            setup_sqlite_for_concurrency(engine)
        ping_idle_connections(engine, self._ping_idle_seconds)
        return engine

    def _new_async_engine(self, config: dict) -> AsyncEngine:
        """An async engine from ``config``, with the idle-connection ping."""
        engine = create_async_engine(**config, hide_parameters=True)
        ping_idle_connections(engine, self._ping_idle_seconds)
        return engine

    def init_worker(self) -> None:
        """Initialize database connections for this worker."""
        if self._worker_initialized:
            return

        from zephyrex.logic.BackgroundWork import reopen

        reopen(self)  # background work (hooks, mail) may run on it again

        if not self.engine_config or not self.async_engine_config:
            raise RuntimeError("Engine configuration not initialized in parent process")

        logger.info("Initializing database connections for worker")

        # Create engines using pre-configured settings
        self.engine = self._new_engine(self.engine_config)
        self.async_engine = self._new_async_engine(self.async_engine_config)
        self.pool_monitor = PoolMonitor(also_report=self._report_permission_cache)
        self.pool_monitor.watch("primary", self.engine)
        self.pool_monitor.watch("primary_async", self.async_engine)
        slow_queries = SlowQueries()
        slow_queries.watch("primary", self.engine)
        slow_queries.watch("primary_async", self.async_engine)

        # Create session factories
        # Plain reads skip BEGIN/ROLLBACK on PostgreSQL (database.LazyBegin);
        # a unit of work still takes its connection from self.engine.
        self._session_factory = sessionmaker(
            autocommit=False,
            autoflush=False,
            bind=lazy_begin_engine(self.engine),
            expire_on_commit=False,
        )

        self._async_session_factory = async_sessionmaker(
            self.async_engine,
            class_=AsyncSession,
            expire_on_commit=False,
            autoflush=False,
        )

        # Item 54 — build per-replica engines + session factories and the
        # `ReplicaPool` that drives round-robin selection. Each replica URL
        # uses the same engine kwargs as primary (pool sizing, pre-ping)
        # but no setup-engine equivalent — replicas are always read-only
        # in the deployment topology, so they never run setup operations.
        self._replica_engines.clear()
        self._replica_session_factories.clear()
        self._replica_async_engines.clear()
        self._replica_async_session_factories.clear()

        # A replica is watched by its place in DB_REPLICA_URLS: a URL holds
        # credentials, and the name becomes a metric label.
        for number, url in enumerate(self.replica_urls, start=1):
            try:
                cfg = dict(self.engine_config)
                cfg["url"] = url
                engine = self._new_engine(cfg)
                self._replica_engines[url] = engine
                self.pool_monitor.watch(f"replica_{number}", engine)
                slow_queries.watch(f"replica_{number}", engine)
                self._replica_session_factories[url] = sessionmaker(
                    autocommit=False,
                    autoflush=False,
                    bind=lazy_begin_engine(engine),
                    expire_on_commit=False,
                )
                # Async replica — use the shared sync-to-async mapping.
                async_cfg = dict(self.async_engine_config)
                async_cfg["url"] = _sync_to_async_url(url)
                async_engine = self._new_async_engine(async_cfg)
                self._replica_async_engines[url] = async_engine
                self.pool_monitor.watch(f"replica_{number}_async", async_engine)
                slow_queries.watch(f"replica_{number}_async", async_engine)
                self._replica_async_session_factories[url] = async_sessionmaker(
                    async_engine,
                    class_=AsyncSession,
                    expire_on_commit=False,
                    autoflush=False,
                )
            except Exception as exc:
                logger.warning(f"Item 54 replica engine init failed for {url}: {exc}")

        # Build the replica pool now that we know which URLs were created.
        self._replica_pool = ReplicaPool(list(self._replica_engines.keys()))

        self._worker_initialized = True

    # ------------------------------------------------------------------
    # Item 54 — replica session selection
    # ------------------------------------------------------------------

    def _select_session_factory(self) -> "sessionmaker":
        """Pick a session factory: replica when @read_only fires AND a
        replica is configured AND no primary write has occurred in this
        request; primary otherwise.

        Read-after-write consistency: once `mark_primary_write_seen()` has
        been called in the current request context, this method binds
        primary regardless of `@read_only`. The contextvar is set by the
        before-flush event listener registered on every primary session.
        An open unit of work (or rollback scope) wins over both: its writes
        are visible only on its own connection.
        """
        unit = self.current_unit()
        if unit is not None:
            return unit.session_factory
        if (
            should_route_to_replica()
            and self._replica_pool is not None
            and self._replica_session_factories
        ):
            url = self._replica_pool.next_url()
            if url is not None and url in self._replica_session_factories:
                return self._replica_session_factories[url]
        if self._session_factory is None:
            raise RuntimeError(_WORKER_NOT_INITIALIZED)
        return self._session_factory

    def _select_async_session_factory(self) -> "async_sessionmaker":
        """Async counterpart of `_select_session_factory`. An async session
        cannot join a unit of work's connection, so asking for one while a
        unit is open is an error, not a silent second transaction."""
        unit = current_unit(self)
        if unit is not None and unit.state == "open":
            raise RuntimeError("Async sessions do not join a unit of work")
        if (
            should_route_to_replica()
            and self._replica_pool is not None
            and self._replica_async_session_factories
        ):
            url = self._replica_pool.next_url()
            if url is not None and url in self._replica_async_session_factories:
                return self._replica_async_session_factories[url]
        if self._async_session_factory is None:
            raise RuntimeError(_WORKER_NOT_INITIALIZED)
        return self._async_session_factory

    def _report_permission_cache(self) -> None:
        """``permission_filter_cache_*`` gauges (SFO #135): the filters held,
        the most that may be, and the hits, misses and evictions so far."""
        from zephyrex.database.StaticPermissions import permission_filter_cache_status
        from zephyrex.lib.Metrics import get_metrics_backend

        metrics = get_metrics_backend()
        for name, value in permission_filter_cache_status(self.Base).items():
            metrics.gauge(f"permission_filter_cache_{name}", value)

    async def close_worker(self) -> None:
        """Clean up database connections for this worker."""
        if not self._worker_initialized:
            return

        logger.info("Closing database connections for worker")

        # Close all active sessions
        self._close_all_sessions()

        # Close any thread-local sessions
        if hasattr(self._thread_local, "session"):
            try:
                self._thread_local.session.close()
            except Exception:
                pass

        if hasattr(self._thread_local, "async_session"):
            try:
                await self._thread_local.async_session.close()
            except Exception:
                pass

        # Dispose engines
        if self.engine:
            try:
                self.engine.dispose()
            except Exception:
                pass

        if self.async_engine:
            try:
                await self.async_engine.dispose()
            except Exception:
                pass

        # Item 54 — dispose replica engines
        for engine in self._replica_engines.values():
            try:
                engine.dispose()
            except Exception:
                pass
        for async_engine in self._replica_async_engines.values():
            try:
                await async_engine.dispose()
            except Exception:
                pass
        self._replica_engines.clear()
        self._replica_session_factories.clear()
        self._replica_async_engines.clear()
        self._replica_async_session_factories.clear()
        self._replica_pool = None
        self.pool_monitor = None

        # Dispose setup engine if it exists
        if self._setup_engine:
            try:
                self._setup_engine.dispose()
            except Exception:
                pass

        self._worker_initialized = False

    def _close_all_sessions(self) -> None:
        """Close all tracked active sessions."""
        with self._sessions_lock:
            # Create a copy to avoid modification during iteration
            sessions_to_close = list(self._active_sessions)
            for session in sessions_to_close:
                try:
                    if hasattr(session, "close"):
                        session.close()
                except Exception as e:
                    logger.warning(f"Error closing session: {e}")
            self._active_sessions.clear()

    def get_session(self) -> Session:
        """Get a database session for this database instance.

        WARNING: This method returns a raw session that MUST be manually closed!
        Consider using get_db() context manager instead for automatic cleanup.

        Item 54 — when `@read_only` is active and a replica is configured,
        the returned session is bound to a replica engine. Otherwise it's
        bound to primary. Read-after-write consistency is preserved by the
        before-flush listener attached below: the first flush against a
        primary session marks the request `primary_write_seen` so subsequent
        reads in the same request bind primary regardless of `@read_only`.

        Returns:
            SQLAlchemy Session connected to this database instance.
        """
        if not self._worker_initialized:
            self.init_worker()

        factory = self._select_session_factory()
        session = factory()
        # Attach the db_manager instance to the session
        setattr(session, "_db_manager", self)

        # Item 54 — register the primary-write watcher only on primary
        # sessions; replica sessions cannot write so the listener would be
        # a misleading no-op there.
        if factory is self._session_factory:
            self._attach_primary_write_listener(session)
        self._join_unit(session, factory)

        # Item 55 — emit `SET LOCAL app.current_<key>` GUCs at every
        # transaction begin. No-op on non-Postgres dialects so SQLite
        # tests stay portable.
        from zephyrex.database.TenantScoped import bind_session_tenant_gucs

        bind_session_tenant_gucs(session)

        # Track the session for cleanup
        with self._sessions_lock:
            self._active_sessions.add(session)

        # Inside a request, the request's end closes it if the caller does
        # not (zephyrex.database.RequestSessions).
        from zephyrex.database.RequestSessions import register_request_session

        register_request_session(session)

        return session  # type: ignore[no-any-return]

    def current_unit(self) -> Optional[UnitOfWork]:
        """The unit of work sessions bind to now: this context's innermost
        open one (checked to be on its own thread), else an open rollback
        scope, else None."""
        unit = current_unit(self)
        if unit is not None and unit.state == "open":
            unit.check_thread()
            return unit
        return self.rollback

    def _join_unit(self, session: Session, factory: Any) -> None:
        """Track a session made from an open unit's factory, so the unit
        closes it when it ends; a committing unit's sessions also mark the
        request as having written to primary."""
        unit = self.current_unit()
        if unit is None or factory is not unit.session_factory:
            return
        unit.track(session)
        if unit.commits:

            def _wrote(_session, flush_context, instances):
                if _session.new or _session.dirty or _session.deleted:
                    unit.wrote = True
                    mark_primary_write_seen()

            event.listen(session, "before_flush", _wrote)

    @contextmanager
    def unit_of_work(self) -> Iterator[UnitOfWork]:
        """One transaction for every sync session of this manager opened in
        the block: committed on a clean exit, rolled back on an error (see
        :mod:`zephyrex.database.UnitOfWork`). Nested, it is a savepoint."""
        with self._unit(commit=True) as unit:
            yield unit

    @contextmanager
    def rollback_scope(self) -> Iterator[RollbackScope]:
        """Run every sync session of this manager inside one outer transaction
        that is rolled back on exit, whatever the sessions commit.

        A unit of work that never commits, held on the manager rather than
        in a context, so sessions opened on any thread join it (the CLI's
        dry run drives the app through a client on another thread).
        Sessions join the outer transaction through a savepoint
        (``join_transaction_mode="create_savepoint"``), so a manager's own
        ``commit()`` only releases its savepoint and its writes stay visible
        to later reads in the scope. pysqlite never begins the outer
        transaction itself, so on SQLite the connection is put in driver
        autocommit and ``BEGIN`` is emitted explicitly; its isolation level
        is restored before the connection returns to the pool. Async
        sessions are not covered (no manager write uses them). While the
        scope is open, managers skip AFTER hooks (see ``hooks.py``) and list
        them in ``skipped_hooks``.
        """
        if self.rollback is not None:
            raise RuntimeError("A rollback scope is already open on this database")
        if current_unit(self) is not None:
            raise RuntimeError("A rollback scope cannot open inside a unit of work")
        with self._unit(commit=False, dry_run=True) as scope:
            yield scope  # type: ignore[misc]

    @contextmanager
    def _unit(self, *, commit: bool, dry_run: bool = False) -> Iterator[UnitOfWork]:
        if not self._worker_initialized:
            self.init_worker()
        if self.engine is None:
            raise RuntimeError(_WORKER_NOT_INITIALIZED)
        parent = None if dry_run else self.current_unit()
        connection: Any = None
        raw: Any = None
        previous_isolation = None
        sqlite = self._database_type == "sqlite"
        if parent is not None:
            unit = UnitOfWork(
                parent.connection,
                parent.connection.begin_nested(),
                parent=parent,
                commit=commit,
            )
        else:
            connection = self.engine.connect()
            raw = connection.connection.dbapi_connection
            previous_isolation = raw.isolation_level if sqlite else None
            if sqlite:
                raw.isolation_level = None
            outer = connection.begin()
            if sqlite:
                connection.exec_driver_sql("BEGIN")
            unit = (
                RollbackScope(connection, outer)
                if dry_run
                else UnitOfWork(connection, outer, commit=commit)
            )

            def release(connection: Any = connection, raw: Any = raw) -> None:
                if sqlite:
                    raw.isolation_level = previous_isolation
                connection.close()

            unit._release = release
        token = None
        if dry_run:
            self.rollback = unit  # type: ignore[assignment]
        else:
            token = push_unit(self, unit)
            if parent is None:
                # A unit its request leaves open is rolled back at the
                # request's end (RequestSessions), never committed.
                from zephyrex.database.RequestSessions import (
                    register_request_session,
                )

                register_request_session(unit)
        committed = False
        try:
            yield unit
        except BaseException as exc:
            if unit.state == "open":
                if isinstance(exc, GeneratorExit):
                    # Entered and never exited, then collected: as wrong as
                    # a unit left open at its request's end.
                    logger.error(
                        "A unit of work was abandoned without being exited; "
                        "rolled back, not committed"
                    )
                unit._end(commit=False)
            raise
        else:
            if unit.state != "open":
                raise RuntimeError(
                    "This unit of work was rolled back when its request ended"
                )
            unit._end(commit=True)
            committed = unit.state == "committed"
        finally:
            if token is not None:
                pop_unit(token)
            if dry_run:
                self.rollback = None
            unit.release()
        if committed and parent is None:
            # Outside the unit now: what runs here commits on its own.
            unit.run_callbacks()

    @staticmethod
    def _attach_primary_write_listener(session: Session) -> None:
        """Register a one-shot before-flush hook that calls
        `mark_primary_write_seen()` on the first non-empty flush.

        Item 54 read-after-write contract: once the request has flushed
        any pending changes against primary, every subsequent read in the
        same request binds primary regardless of `@read_only`. The flush
        is the canonical "we wrote" signal because SA bundles all dirty/
        new/deleted instances into a flush call.
        """

        def _before_flush(_session, flush_context, instances):
            if _session.new or _session.dirty or _session.deleted:
                mark_primary_write_seen()

        event.listen(session, "before_flush", _before_flush)

    @contextmanager
    def _get_db_session(
        self, *, auto_commit: bool = True
    ) -> Generator[Session, None, None]:
        """
        Internal method for getting a database session.

        Item 54 — when `@read_only` is active and a replica is configured,
        the session is bound to a replica engine; otherwise primary. The
        before-flush listener on primary sessions trips
        `mark_primary_write_seen()` so subsequent reads in the same logical
        request bind primary regardless of `@read_only`.

        Args:
            auto_commit: If True, automatically commits if no exceptions occur
        """
        if not self._worker_initialized:
            self.init_worker()

        factory = self._select_session_factory()
        session = factory()
        if factory is self._session_factory:
            self._attach_primary_write_listener(session)
        self._join_unit(session, factory)

        # Item 55 — RLS GUC binder (no-op on SQLite).
        from zephyrex.database.TenantScoped import bind_session_tenant_gucs

        bind_session_tenant_gucs(session)

        # Track the session
        with self._sessions_lock:
            self._active_sessions.add(session)

        # Store in thread-local for cleanup testing
        self._thread_local.session = session

        try:
            yield session
            if auto_commit:
                session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            try:
                session.close()
            except Exception as e:
                logger.warning(f"Error closing session: {e}")
            finally:
                # Remove from tracking
                with self._sessions_lock:
                    self._active_sessions.discard(session)

    @asynccontextmanager
    async def _get_async_db_session(
        self, *, auto_commit: bool = True
    ) -> AsyncGenerator[AsyncSession, None]:
        """
        Internal method for getting an async database session.

        Item 54 — replica routing applies symmetrically to async sessions:
        `@read_only` + replica configured → bind a replica session; else
        bind primary. The async before-flush listener trips
        `mark_primary_write_seen()` on primary sessions only.

        Args:
            auto_commit: If True, automatically commits if no exceptions occur
        """
        if not self._worker_initialized:
            self.init_worker()

        factory = self._select_async_session_factory()
        async with factory() as session:
            if factory is self._async_session_factory:
                self._attach_primary_write_listener_async(session)
            # Item 55 — async RLS GUC binder. SA's async session exposes
            # `sync_session` as a proxy for SA event hooks; the binder
            # attaches the same `after_begin` listener there.
            from zephyrex.database.TenantScoped import (
                bind_session_tenant_gucs,
            )

            sync_proxy = getattr(session, "sync_session", None)
            if sync_proxy is not None:
                bind_session_tenant_gucs(sync_proxy)
            try:
                yield session
                if auto_commit:
                    await session.commit()
            except Exception:
                await session.rollback()
                raise

    @staticmethod
    def _attach_primary_write_listener_async(session: AsyncSession) -> None:
        """Async counterpart of `_attach_primary_write_listener`.

        SA's async session exposes a `sync_session` proxy whose `before_flush`
        event is the right hook for the same write-detection contract.
        """
        sync_proxy = getattr(session, "sync_session", None)
        if sync_proxy is None:
            return

        def _before_flush(_session, flush_context, instances):
            if _session.new or _session.dirty or _session.deleted:
                mark_primary_write_seen()

        event.listen(sync_proxy, "before_flush", _before_flush)

    def get_db(self, auto_commit: bool = True) -> Generator[Session, None, None]:
        """
        FastAPI dependency for getting a database session.
        Args:
            auto_commit: If True, automatically commits if no exceptions occur.
                       Set to False when you need to control transaction boundaries manually.

        Usage:
            # Auto-commit mode (default)
            @router.get("/")
            def endpoint(db: Session = Depends(db_manager.get_db)):
                user = db.query(User).first()
                # Transaction automatically committed if no exceptions

            # Manual commit mode
            @router.get("/")
            def endpoint(db: Session = Depends(Depends(lambda: db_manager.get_db(auto_commit=False)))):
                user = db.query(User).first()
                db.commit()  # Manual commit required
        """
        with self._get_db_session(auto_commit=auto_commit) as session:
            yield session

    async def get_async_db(
        self, auto_commit: bool = True
    ) -> AsyncGenerator[AsyncSession, None]:
        """
        FastAPI dependency for getting an async database session.
        Args:
            auto_commit: If True, automatically commits if no exceptions occur.
                       Set to False when you need to control transaction boundaries manually.

        Usage:
            # Auto-commit mode (default)
            @router.get("/")
            async def endpoint(db: AsyncSession = Depends(db_manager.get_async_db)):
                result = await db.execute(select(User))
                # Transaction automatically committed if no exceptions

            # Manual commit mode
            @router.get("/")
            async def endpoint(
                db: AsyncSession = Depends(lambda: db_manager.get_async_db(auto_commit=False))
            ):
                result = await db.execute(select(User))
                await db.commit()  # Manual commit required
        """
        async with self._get_async_db_session(auto_commit=auto_commit) as session:
            yield session

    def cleanup_thread(self) -> None:
        """Clean up thread-local resources."""
        if hasattr(self._thread_local, "session"):
            try:
                self._thread_local.session.close()
            except Exception:
                pass  # Session might already be closed
            delattr(self._thread_local, "session")

    def dispose_all(self) -> None:
        """Dispose all engines and clean up resources."""
        from zephyrex.logic.BackgroundWork import drain

        # Background work (non-blocking hooks, mail) finishes or is cancelled
        # first: run later, it would reopen the disposed engine's pool.
        drain(self)

        # Close all active sessions first
        self._close_all_sessions()

        # Dispose setup engine
        if self._setup_engine:
            try:
                self._setup_engine.dispose()
            except Exception:
                pass

        # Dispose worker engines
        if self.engine:
            try:
                self.engine.dispose()
            except Exception:
                pass

        if self.async_engine:
            _dispose_async_engine(self.async_engine)

        # Replica engines hold pools of their own, as close_worker knows;
        # left alone they kept their connections (and, on SQLite, open
        # files) until the process exited.
        for engine in self._replica_engines.values():
            try:
                engine.dispose()
            except Exception:
                pass
        for async_engine in self._replica_async_engines.values():
            _dispose_async_engine(async_engine)

    def get_active_session_count(self) -> int:
        """Get the number of currently active sessions (for debugging)."""
        with self._sessions_lock:
            return len(self._active_sessions)


def db_name_to_path(
    db_name: str, base_dir: Optional[str] = None, full_url: bool = False
):
    """Convert database name to file path or URL.

    Args:
        db_name: Database name (e.g., "test.migration.meta")
        base_dir: Base directory for the database file. If None, uses DATABASE_PATH or current file directory
        full_url: If True, returns full SQLite URL; if False, returns file path

    Returns:
        str: Database file path or SQLite URL depending on full_url parameter
    """
    # Determine base directory
    if base_dir is None:
        base_dir = (
            os.getenv("DATABASE_PATH") or env("DATABASE_PATH")
            if os.getenv("DATABASE_PATH") or env("DATABASE_PATH")
            else os.getcwd()
        )

    # Normalize the database path
    base_dir = os.path.abspath(base_dir)

    # Create database filename with .db extension
    db_filename = f"{db_name}.db"
    db_file = os.path.join(base_dir, db_filename)

    # Ensure path is absolute
    if not os.path.isabs(db_file):
        db_file = os.path.abspath(db_file)

    # Ensure proper Windows path format with backslashes for SQLite
    if os.name == "nt":  # Windows system
        db_file = db_file.replace("/", "\\")

    if full_url:
        return f"sqlite:///{db_file}"
    else:
        return db_file
