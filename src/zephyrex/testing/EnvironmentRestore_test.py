# SPDX-License-Identifier: AGPL-3.0-or-later
"""Each test gets back the environment it started with.

Environment_test's clean_environment restored the variables through
monkeypatch, which recorded the test's values as the ones to put back:
APP_EXTENSIONS="auth,email,database" outlived it, and every later boot on
the worker failed on an extension called "auth" that no root holds
(OffLoop_test on gw0, sf-data-06). The harness's autouse fixture now puts
the whole environment back after each test, whatever the test did.
"""

import os

import pytest

from zephyrex.testing.fixtures import restore_environment

_LEAKED = "test.environment-restore.leaked"


def test_a_test_that_changes_the_environment():
    os.environ["APP_EXTENSIONS"] = "auth,email,database"
    os.environ["ZEPHYREX_ENV_RESTORE_PROBE"] = _LEAKED


def test_the_next_test_starts_from_the_environment_before_it():
    """Runs after the one above on the same worker (loadscope keeps a module
    on one worker, in order)."""
    assert os.environ.get("APP_EXTENSIONS") != "auth,email,database"
    assert "ZEPHYREX_ENV_RESTORE_PROBE" not in os.environ


def test_restore_environment_drops_added_and_resets_changed(monkeypatch):
    monkeypatch.setenv("ZEPHYREX_ENV_RESTORE_KEPT", "original")
    monkeypatch.setenv("ZEPHYREX_ENV_RESTORE_GONE", "original")
    before = dict(os.environ)
    os.environ["ZEPHYREX_ENV_RESTORE_KEPT"] = "changed"
    del os.environ["ZEPHYREX_ENV_RESTORE_GONE"]
    os.environ["ZEPHYREX_ENV_RESTORE_ADDED"] = "new"

    put_back = restore_environment(before)

    assert os.environ == before
    assert put_back == [
        "ZEPHYREX_ENV_RESTORE_ADDED",
        "ZEPHYREX_ENV_RESTORE_GONE",
        "ZEPHYREX_ENV_RESTORE_KEPT",
    ]
