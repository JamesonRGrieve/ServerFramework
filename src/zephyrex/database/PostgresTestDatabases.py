# SPDX-License-Identifier: AGPL-3.0-or-later
"""Run the test suite against a real PostgreSQL server (test-only).

A pytest plugin, off unless ``ZEPHYREX_TEST_DATABASE=postgresql``::

    ZEPHYREX_TEST_DATABASE=postgresql pytest -p zephyrex.database.PostgresTestDatabases ...

On SQLite a test database is a file that appears on first connect and that
``remove_test_database`` deletes. A server database has to be made and
dropped, so with the plugin on:

- ``DATABASE_TYPE`` and the connection settings default to the runner's test
  server (``ZEPHYREX_TEST_PG_HOST``/``_PORT``/``_USER``, default
  ``localhost``/``5432``/``sf_test``). No password is set: libpq reads it
  from ``~/.pgpass``.
- every database a test names is created on first use as a copy of the
  template database (``ZEPHYREX_TEST_PG_TEMPLATE``, default ``sf_test``).
  The name carries a per-run token, so concurrent runs on one server never
  share a database, and a name over PostgreSQL's 63-byte identifier limit
  (which the server would silently truncate, merging two databases) is cut
  and suffixed with a hash of the whole name.
- ``remove_test_database`` also drops the app's database, and the run's
  controller drops every database carrying its token when the session ends.

Administrative statements run on the ``postgres`` maintenance database:
``CREATE DATABASE ... TEMPLATE`` fails while anyone is connected to the
template, so nothing here connects to it.
"""

import hashlib
import os
import threading
import uuid
from typing import Any, Dict, Set

ENABLE_ENV = "ZEPHYREX_TEST_DATABASE"
_RUN_ENV = "ZEPHYREX_TEST_PG_RUN"
_MAX_NAME_BYTES = 63

_created: Set[str] = set()
_lock = threading.Lock()


def enabled() -> bool:
    return os.environ.get(ENABLE_ENV, "").lower() == "postgresql"


def _settings() -> Dict[str, str]:
    return {
        "host": os.environ.get("ZEPHYREX_TEST_PG_HOST", "localhost"),
        "port": os.environ.get("ZEPHYREX_TEST_PG_PORT", "5432"),
        "user": os.environ.get("ZEPHYREX_TEST_PG_USER", "sf_test"),
        "template": os.environ.get("ZEPHYREX_TEST_PG_TEMPLATE", "sf_test"),
    }


def run_token() -> str:
    return os.environ[_RUN_ENV]


def server_name(logical: str) -> str:
    """The database a test's logical name maps to: run token first, and
    never longer than PostgreSQL keeps."""
    name = f"zt{run_token()}_{logical}"
    if len(name.encode()) <= _MAX_NAME_BYTES:
        return name
    digest = hashlib.sha1(name.encode()).hexdigest()[:12]
    head = name.encode()[: _MAX_NAME_BYTES - len(digest) - 1].decode("utf-8", "ignore")
    return f"{head}_{digest}"


def _admin_engine() -> Any:
    from sqlalchemy import create_engine

    s = _settings()
    return create_engine(
        f"postgresql+psycopg://{s['user']}@{s['host']}:{s['port']}/postgres",
        isolation_level="AUTOCOMMIT",
        pool_size=1,
        max_overflow=0,
    )


_admin: Any = None


def _admin_execute(sql: str, fetch: bool = False, **params: Any) -> Any:
    global _admin
    from sqlalchemy import text

    with _lock:
        if _admin is None:
            _admin = _admin_engine()
        with _admin.connect() as conn:
            result = conn.execute(text(sql), params)
            return result.fetchall() if fetch else None


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def ensure_database(name: str) -> None:
    if name in _created:
        return
    exists = _admin_execute(
        "SELECT 1 FROM pg_database WHERE datname = :n", fetch=True, n=name
    )
    if not exists:
        template = _settings()["template"]
        _admin_execute(f"CREATE DATABASE {_quote(name)} TEMPLATE {_quote(template)}")
    _created.add(name)


def drop_database(name: str) -> None:
    _admin_execute(f"DROP DATABASE IF EXISTS {_quote(name)} WITH (FORCE)")
    _created.discard(name)


def drop_run_databases() -> int:
    rows = _admin_execute(
        "SELECT datname FROM pg_database WHERE datname LIKE :p",
        fetch=True,
        p=f"zt{run_token()}\\_%",
    )
    for (name,) in rows:
        drop_database(name)
    return len(rows)


def _install() -> None:
    """Point the framework's database lookup and the fixtures' teardown at
    the server."""
    from zephyrex.database import DatabaseManager as dbm
    from zephyrex.testing import fixtures

    original_info = dbm.get_database_info

    def get_database_info(db_prefix: str = "") -> Dict[str, Any]:
        info: Dict[str, Any] = original_info(db_prefix)
        # A test that swaps the whole environment for its own settings
        # (patch.dict(..., clear=True)) asks for exactly those: no run token,
        # no redirect.
        if info["type"] != "postgresql" or _RUN_ENV not in os.environ:
            return info
        name = server_name(info["name"])
        s = _settings()
        ensure_database(name)
        url = f"postgresql+psycopg://{s['user']}@{s['host']}:{s['port']}/{name}"
        return {**info, "name": name, "url": url}

    setattr(dbm, "get_database_info", get_database_info)

    original_remove = fixtures.remove_test_database

    def remove_test_database(app: Any) -> None:
        original_remove(app)
        manager = app.state.model_registry.database_manager
        if manager.DATABASE_TYPE == "postgresql":
            drop_database(manager.DATABASE_NAME)

    setattr(fixtures, "remove_test_database", remove_test_database)


# Settings first, at import: ``-p`` loads this before the root conftest,
# which reads DATABASE_* only with setdefault.
if enabled():
    if os.environ.get("PYTEST_XDIST_WORKER") is None:
        os.environ.setdefault(_RUN_ENV, uuid.uuid4().hex[:8])
    _s = _settings()
    os.environ["DATABASE_TYPE"] = "postgresql"
    os.environ["DATABASE_HOST"] = _s["host"]
    os.environ["DATABASE_PORT"] = _s["port"]
    os.environ["DATABASE_USER"] = _s["user"]
    os.environ["DATABASE_PASSWORD"] = ""
    os.environ["DATABASE_SSL"] = "disable"


def pytest_configure(config: Any) -> None:
    if enabled():
        _install()


def pytest_sessionfinish(session: Any, exitstatus: Any) -> None:
    if enabled() and os.environ.get("PYTEST_XDIST_WORKER") is None:
        dropped = drop_run_databases()
        print(
            f"\nPostgresTestDatabases: dropped {dropped} database(s) of run {run_token()}"
        )
