# SPDX-License-Identifier: AGPL-3.0-or-later
"""A best-effort step that fails leaves the operation standing, and leaves a
log line: it used to pass silently."""

from __future__ import annotations

from typing import Any, List, Tuple

import pytest
from fastapi import Response

import zephyrex.logic.AbstractLogicManager.manager as manager_module
import zephyrex.logic.BLL_Auth.user as user_module
from zephyrex.logic.AbstractLogicManager_cache_test import _Cache
from zephyrex.logic.BLL_Auth import TeamManager, UserManager, _metadata_hooks
from zephyrex.logic.RootAccess import root_id
from zephyrex.testing.factories import create_user


class _Log:
    """The levels a module logs at, recorded."""

    def __init__(self) -> None:
        self.lines: List[Tuple[str, str]] = []

    def __getattr__(self, level: str) -> Any:
        def record(message: str, *args: Any, **kwargs: Any) -> None:
            self.lines.append((level, message % args if args else message))

        return record

    def at(self, level: str) -> List[str]:
        return [line for lvl, line in self.lines if lvl == level]


def test_a_failing_preferences_hook_is_reported_and_login_completes(
    server: Any, model_registry: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = create_user(server)
    log = _Log()
    monkeypatch.setattr(user_module, "logger", log)

    def broken_preferences(user_id: str, registry: Any) -> Any:
        raise RuntimeError("metadata table missing")

    monkeypatch.setitem(_metadata_hooks, "list_preferences", broken_preferences)
    signed_in = UserManager._complete_login(
        {"id": user.id, "email": user.email}, model_registry, Response()
    )
    assert signed_in  # the login stands
    assert any(
        "list_preferences hook failed" in line and "metadata table missing" in line
        for line in log.at("warning")
    )


def test_a_deleted_row_the_cache_cannot_evict_is_reported(
    server: Any, model_registry: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both invalidate attempts failing left the deleted row cached, and
    nothing said so."""
    cache = _Cache()
    monkeypatch.setattr(manager_module, "_entity_cache", cache)
    log = _Log()
    monkeypatch.setattr(manager_module, "logger", log)
    owner = create_user(server)
    teams = TeamManager(requester_id=owner.id, model_registry=model_registry)
    team = teams.create(name="evict-me")
    cache.fail = True
    teams.delete(id=team.id)  # the delete stands
    assert any(
        "Could not evict deleted" in line and str(team.id) in line
        for line in log.at("warning")
    )


def test_a_failing_cache_read_is_logged_at_debug(
    server: Any, model_registry: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = _Cache()
    monkeypatch.setattr(manager_module, "_entity_cache", cache)
    owner = create_user(server)
    teams = TeamManager(requester_id=owner.id, model_registry=model_registry)
    team = teams.create(name="read-through")
    # Only ROOT reading by id alone is answered from the cache (its rows
    # carry no access rules); anyone else reads the database.
    as_root = TeamManager(requester_id=root_id(), model_registry=model_registry)
    log = _Log()
    monkeypatch.setattr(manager_module, "logger", log)
    cache.fail = True
    assert as_root.get(id=team.id).name == "read-through"  # the database answers
    assert any("Entity cache read" in line for line in log.at("debug"))
