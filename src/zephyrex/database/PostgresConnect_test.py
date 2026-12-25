# SPDX-License-Identifier: AGPL-3.0-or-later
"""The URLs the server builds reach a real PostgreSQL, sync and async.

- Over TCP with ``DATABASE_SSL=require`` both engines connect over TLS. The
  async engine could not connect at all before: asyncpg was handed libpq's
  ``sslmode`` keyword and raised TypeError.
- With a socket directory as ``DATABASE_HOST`` both engines connect over the
  unix socket, without TLS, as a database on the same host should be
  reached (Zephyrex RPG measured TLS on its own loopback, 2026-12-24).

These need the PostgresTestDatabases plugin (``ZEPHYREX_TEST_DATABASE=
postgresql``); on SQLite they skip. The password comes from ~/.pgpass, as
the plugin's own connections do.
"""

import asyncio
import os
from typing import Dict

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.ext.asyncio import create_async_engine

from zephyrex.database import PostgresTestDatabases
from zephyrex.database.DatabaseManager import _sync_to_async_url, get_database_info

_TLS_IN_USE = text("SELECT ssl FROM pg_stat_ssl WHERE pid = pg_backend_pid()")
_ON_A_SOCKET = text("SELECT inet_client_addr() IS NULL")


@pytest.fixture
def server_env() -> Dict[str, str]:
    if not PostgresTestDatabases.enabled():
        pytest.skip("needs PostgreSQL (the PostgresTestDatabases plugin)")
    name = PostgresTestDatabases.server_name("connect")
    PostgresTestDatabases.ensure_database(name)
    return {
        "DATABASE_TYPE": "postgresql",
        "DATABASE_NAME": name,
        "DATABASE_USER": os.environ.get("ZEPHYREX_TEST_PG_USER", "sf_test"),
        "DATABASE_PASSWORD": "",
        "DATABASE_HOST": os.environ.get("ZEPHYREX_TEST_PG_HOST", "localhost"),
        "DATABASE_PORT": os.environ.get("ZEPHYREX_TEST_PG_PORT", "5432"),
        "DATABASE_SSL": "require",
    }


def _built_url(monkeypatch: pytest.MonkeyPatch, settings: Dict[str, str]) -> URL:
    """The server's URL for ``settings``, password left to ~/.pgpass.

    The plugin redirects get_database_info to its own URL while its run
    token is set; without the token the framework's URL is built as a
    deployment builds it."""
    monkeypatch.delenv(PostgresTestDatabases._RUN_ENV, raising=False)
    for key, value in settings.items():
        monkeypatch.setenv(key, value)
    return make_url(get_database_info()["url"]).set(password=None)


def _both_engines(url: URL) -> Dict[str, bool]:
    rendered = url.render_as_string(hide_password=False)
    sync_engine = create_engine(rendered)
    try:
        with sync_engine.connect() as connection:
            sync_tls = bool(connection.execute(_TLS_IN_USE).scalar())
            sync_socket = bool(connection.execute(_ON_A_SOCKET).scalar())
    finally:
        sync_engine.dispose()

    async def _async_probe() -> Dict[str, bool]:
        engine = create_async_engine(_sync_to_async_url(rendered))
        try:
            async with engine.connect() as connection:
                tls = (await connection.execute(_TLS_IN_USE)).scalar()
                socket = (await connection.execute(_ON_A_SOCKET)).scalar()
        finally:
            await engine.dispose()
        return {"async_tls": bool(tls), "async_socket": bool(socket)}

    return {
        "sync_tls": sync_tls,
        "sync_socket": sync_socket,
        **asyncio.run(_async_probe()),
    }


def test_both_engines_reach_a_tls_server_over_tcp(server_env, monkeypatch):
    url = _built_url(monkeypatch, server_env)
    probed = _both_engines(url)
    assert probed["sync_socket"] is False and probed["async_socket"] is False
    assert probed["sync_tls"] is True
    assert probed["async_tls"] is True


def test_a_socket_directory_reaches_the_server_without_tls(server_env, monkeypatch):
    socket_dir = os.environ.get("ZEPHYREX_TEST_PG_SOCKET", "/var/run/postgresql")
    if not os.path.isdir(socket_dir):
        pytest.skip(f"no PostgreSQL socket directory at {socket_dir}")
    url = _built_url(monkeypatch, {**server_env, "DATABASE_HOST": socket_dir})
    assert _both_engines(url) == {
        "sync_tls": False,
        "sync_socket": True,
        "async_tls": False,
        "async_socket": True,
    }
