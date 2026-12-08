# SPDX-License-Identifier: AGPL-3.0-or-later
"""
Fixtures for migration system tests.

Reuses the session-scoped `server` fixture from src/conftest.py for tests that
need a fully-booted app with extensions; provides per-function MigrationManager
fixtures backed by a tmp_path SQLite for tests that exercise MigrationManager
directly.
"""

import os
import sqlite3

import pytest


@pytest.fixture(scope="function")
def migration_db_info(tmp_path):
    """Per-function SQLite DB info dict suitable for MigrationManager(custom_db_info=...)."""
    worker_id = os.environ.get("PYTEST_XDIST_WORKER", "main")
    db_file = tmp_path / f"test.migration.{worker_id}.database.db"
    return {
        "type": "sqlite",
        "name": f"test.migration.{worker_id}.database",
        "url": f"sqlite:///{db_file}",
        "file_path": str(db_file),
    }


@pytest.fixture(scope="function")
def migration_manager(migration_db_info):
    """A fresh MigrationManager in test_mode bound to a tmp_path SQLite.

    It used to put the package directory (src/zephyrex) on ``sys.path`` for
    good, which exposed ``lib``/``extensions`` as top-level packages to every
    later test on the worker and failed Migration_paths_test after it."""
    from zephyrex.database.migrations.Migration import MigrationManager

    with MigrationManager(test_mode=True, custom_db_info=migration_db_info) as manager:
        yield manager


@pytest.fixture(scope="function")
def sqlite_connect():
    """Helper to open a sqlite3 connection from a `sqlite:///<path>` URL."""

    def _connect(url: str):
        prefix = "sqlite:///"
        assert url.startswith(prefix), f"unexpected db url: {url}"
        return sqlite3.connect(url[len(prefix) :])

    return _connect
