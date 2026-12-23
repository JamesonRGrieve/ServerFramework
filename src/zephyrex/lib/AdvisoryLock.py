# SPDX-License-Identifier: AGPL-3.0-or-later
"""Advisory locking primitive (Item 53).

Canonical advisory-lock abstraction that callers reach for instead of rolling
their own ``SELECT ... FOR UPDATE`` / ``threading.Lock`` / ad-hoc patterns.

Two backends ship:

- ``InMemoryAdvisoryLock``: per-process ``asyncio.Lock`` keyed by name. Default,
  appropriate for tests and single-process deployments.
- ``PostgresAdvisoryLock``: uses ``pg_advisory_xact_lock(hashtext(name))`` for
  cross-process serialization with auto-release on transaction commit/rollback.
  DB binding is deferred via a session_provider injection point.

Backend selection is controlled by the ``LOCK_BACKEND`` environment variable
(``"postgres"`` or ``"memory"``; default is ``"memory"``).

``OncePerServerLock`` is the other shape: a try-lock a worker process holds
for its lifetime, so that of a server's workers exactly one does a job
(a background service declared ``once_per_server``).

Usage::

    async with acquire_lock("payment.subscription_renew:user-42", timeout=5):
        ...
"""

from __future__ import annotations

import asyncio
import os
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Callable, Dict, Optional


class LockTimeoutError(Exception):
    """Raised when an advisory lock cannot be acquired within the configured timeout."""


# ---------------------------------------------------------------------------
# In-memory backend
# ---------------------------------------------------------------------------


class InMemoryAdvisoryLock:
    """A process-local advisory lock, keyed by name."""

    _locks: Dict[str, asyncio.Lock] = {}

    def __init__(self, name: str, timeout: Optional[float] = None) -> None:
        self.name = name
        self.timeout = timeout
        self._lock: Optional[asyncio.Lock] = None
        self._acquired = False

    @classmethod
    def _lock_for(cls, name: str) -> asyncio.Lock:
        lock = cls._locks.get(name)
        if lock is None:
            lock = asyncio.Lock()
            cls._locks[name] = lock
        return lock

    async def __aenter__(self) -> "InMemoryAdvisoryLock":
        self._lock = self._lock_for(self.name)
        if self.timeout is None:
            await self._lock.acquire()
        else:
            try:
                await asyncio.wait_for(self._lock.acquire(), timeout=self.timeout)
            except asyncio.TimeoutError as e:
                raise LockTimeoutError(
                    f"Timed out acquiring in-memory advisory lock {self.name!r}"
                    f" after {self.timeout}s"
                ) from e
        self._acquired = True
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        if self._acquired and self._lock is not None and self._lock.locked():
            self._lock.release()
            self._acquired = False


# ---------------------------------------------------------------------------
# Postgres backend
# ---------------------------------------------------------------------------


SessionProvider = Callable[[], object]


class PostgresAdvisoryLock:
    """Postgres advisory lock using ``pg_advisory_xact_lock(hashtext(name))``.

    Transaction-scoped by default for safety: the lock auto-releases on commit
    or rollback, matching the framework's preferred lifecycle.
    """

    def __init__(
        self,
        name: str,
        timeout: Optional[float] = None,
        session_provider: Optional[SessionProvider] = None,
    ) -> None:
        self.name = name
        self.timeout = timeout
        self._session_provider = session_provider
        self._session = None
        self._acquired = False

    async def __aenter__(self) -> "PostgresAdvisoryLock":
        from sqlalchemy import text

        if self._session_provider is None:
            raise RuntimeError(
                "PostgresAdvisoryLock requires a session_provider injection."
            )
        self._session = self._session_provider()  # type: ignore[assignment]
        session: Any = self._session

        def acquire() -> None:
            # Waiting for the lock blocks: on a worker thread, not the loop.
            if self.timeout is not None:
                ms = int(self.timeout * 1000)
                session.execute(text(f"SET LOCAL lock_timeout = '{ms}ms'"))
            session.execute(
                text("SELECT pg_advisory_xact_lock(hashtext(:name))"),
                {"name": self.name},
            )

        try:
            await asyncio.to_thread(acquire)
            self._acquired = True
        except Exception as e:
            # Postgres raises a generic operational error on lock_timeout.
            if "lock timeout" in str(e).lower() or "canceling" in str(e).lower():
                raise LockTimeoutError(
                    f"Timed out acquiring Postgres advisory lock {self.name!r}"
                ) from e
            raise
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        # Transaction-scoped locks release automatically on commit/rollback.
        # We do not force commit here; the caller controls the transaction.
        self._acquired = False


# ---------------------------------------------------------------------------
# Process-lifetime try-lock: which worker does a job once per server
# ---------------------------------------------------------------------------


class OncePerServerLock:
    """Which of a server's worker processes does a job that wants doing once.

    The one holding the lock does; :meth:`held` takes it when it is free and
    never waits. The holder keeps it for as long as its process lives: on
    Postgres a session advisory lock (``pg_try_advisory_lock(hashtext(name))``)
    on an autocommit connection of its own, taken out of the pool so that
    closing it ends the session; on any other database an exclusive ``flock``
    on a file named for the lock and the database, so the workers of one host
    share it. When the holder's process or connection ends, the lock is freed
    and the next to ask takes over. A worker that lost asks again at most
    every ``retry_seconds``, so it does not open a connection on every pass.
    An error while asking (the database away) answers "not this pass" and is
    logged; it never raises (Zephyrex RPG Wiki's OneWorker, 2026-12-23)."""

    def __init__(self, name: str, retry_seconds: float = 5.0) -> None:
        self.name = name
        self.retry_seconds = retry_seconds
        self._connection: Any = None
        self._file: Any = None
        self._next_try = 0.0

    def held(self, engine: Any) -> bool:
        """Whether this process is the one, taking the lock when it is free."""
        import time

        from zephyrex.lib.Logging import logger

        if self._still_held():
            return True
        now = time.monotonic()
        if now < self._next_try:
            return False
        try:
            won = (
                self._take_postgres(engine)
                if engine.dialect.name == "postgresql"
                else self._take_file(engine)
            )
        except Exception as error:  # noqa: BLE001 - not the one this pass
            logger.warning(f"{self.name}: asking for the server lock: {error}")
            won = False
        if not won:
            self._next_try = now + self.retry_seconds
        return won

    def release(self) -> None:
        """Give the lock up (a stopping service); safe to call when not held."""
        connection, self._connection = self._connection, None
        if connection is not None:
            try:
                connection.close()
            except Exception:  # noqa: BLE001 - already gone, and the lock with it
                pass
        handle, self._file = self._file, None
        if handle is not None:
            try:
                handle.close()
            except Exception:  # noqa: BLE001
                pass

    def _still_held(self) -> bool:
        if self._file is not None:
            return True
        if self._connection is None:
            return False
        from sqlalchemy import text

        try:
            self._connection.execute(text("SELECT 1"))
            return True
        except Exception:  # noqa: BLE001 - the session is gone, and the lock with it
            self.release()
            return False

    def _take_postgres(self, engine: Any) -> bool:
        from sqlalchemy import text

        # Autocommit: the lock is the session's, so no transaction stays open.
        connection = engine.connect().execution_options(isolation_level="AUTOCOMMIT")
        try:
            won = bool(
                connection.execute(
                    text("SELECT pg_try_advisory_lock(hashtext(:name))"),
                    {"name": self.name},
                ).scalar()
            )
        except Exception:
            connection.invalidate()
            connection.close()
            raise
        if not won:
            connection.close()
            return False
        # Out of the pool: a pooled connection, returned, would keep the lock.
        connection.detach()
        self._connection = connection
        return True

    def _take_file(self, engine: Any) -> bool:
        import fcntl
        import hashlib
        import tempfile

        where = engine.url.render_as_string(hide_password=True)
        digest = hashlib.sha256(f"{self.name}\0{where}".encode()).hexdigest()[:32]
        path = os.path.join(tempfile.gettempdir(), f"zephyrex-once-{digest}.lock")
        handle = open(path, "a")
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            handle.close()
            return False
        except Exception:
            handle.close()
            raise
        self._file = handle
        return True


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


# Optional session provider for Postgres backend. Callers wire this up at
# bootstrap time if they want the postgres backend to be functional without
# passing the provider per-call.
_global_postgres_session_provider: Optional[SessionProvider] = None


def set_postgres_session_provider(provider: Optional[SessionProvider]) -> None:
    """Configure a global session provider for the Postgres backend."""
    global _global_postgres_session_provider
    _global_postgres_session_provider = provider


def _select_backend() -> str:
    return os.environ.get("LOCK_BACKEND", "memory").strip().lower()


@asynccontextmanager
async def acquire_lock(
    name: str,
    timeout: Optional[float] = None,
    session_provider: Optional[SessionProvider] = None,
) -> AsyncIterator[None]:
    """Acquire an advisory lock by name.

    Backend is selected via the ``LOCK_BACKEND`` environment variable. Raises
    :class:`LockTimeoutError` if ``timeout`` is provided and exhausted.
    """
    backend = _select_backend()
    if backend == "postgres":
        provider = session_provider or _global_postgres_session_provider
        lock = PostgresAdvisoryLock(name, timeout=timeout, session_provider=provider)
    else:
        lock = InMemoryAdvisoryLock(name, timeout=timeout)  # type: ignore[assignment]
    async with lock:
        yield
