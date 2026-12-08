# SPDX-License-Identifier: AGPL-3.0-or-later
"""The Postgres test harness's naming, which needs no server: every name
carries the run's token and fits PostgreSQL's 63-byte identifier limit
without two logical names landing on one database."""

import os
from unittest.mock import patch

import pytest

from zephyrex.database import PostgresTestDatabases as harness


@pytest.fixture
def run(monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setenv("ZEPHYREX_TEST_PG_RUN", "a1b2c3d4")
    return "a1b2c3d4"


def test_a_short_name_keeps_its_logical_name_after_the_run_token(run: str) -> None:
    assert harness.server_name("test.static.db") == f"zt{run}_test.static.db"


def test_a_long_name_fits_the_limit_and_stays_distinct(run: str) -> None:
    stem = "test.auth_recovery_questions.gw11.0123abcd.zephyrex_test_database"
    first = harness.server_name(stem + ".one")
    second = harness.server_name(stem + ".two")
    assert len(first.encode()) <= 63 and len(second.encode()) <= 63
    assert first != second
    assert first.startswith(f"zt{run}_test.auth")
    assert harness.server_name(stem + ".one") == first


def test_a_multibyte_name_is_cut_on_a_character_boundary(run: str) -> None:
    name = harness.server_name("test." + "é" * 60)
    assert len(name.encode()) <= 63
    name.encode().decode("utf-8")


def test_the_harness_is_off_unless_asked_for(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ZEPHYREX_TEST_DATABASE", raising=False)
    assert not harness.enabled()
    monkeypatch.setenv("ZEPHYREX_TEST_DATABASE", "postgresql")
    assert harness.enabled()


def test_a_test_with_its_own_environment_is_not_redirected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A test that replaces the whole environment (so no run token) gets the
    URL its own settings name, not the harness's server."""
    from zephyrex.database import DatabaseManager as dbm
    from zephyrex.testing import fixtures

    # _install patches both; monkeypatch puts the originals back.
    monkeypatch.setattr(dbm, "get_database_info", dbm.get_database_info)
    monkeypatch.setattr(fixtures, "remove_test_database", fixtures.remove_test_database)
    harness._install()
    env = {
        "DATABASE_TYPE": "postgresql",
        "DATABASE_NAME": "app",
        "DATABASE_USER": "user",
        "DATABASE_PASSWORD": "pass",
        "DATABASE_HOST": "db.example",
        "DATABASE_PORT": "5432",
        "DATABASE_SSL": "disable",
    }
    with patch.dict(os.environ, env, clear=True):
        url = dbm.get_database_info()["url"]
    assert url == "postgresql+psycopg://user:pass@db.example:5432/app"
