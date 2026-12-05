# SPDX-License-Identifier: AGPL-3.0-or-later
"""What the entity cache holds after a manager creates, reads and writes a
row (characterization: one helper, _cache_entity, now does every put), and
that a cache failing never fails the operation."""

from __future__ import annotations

from typing import Any, Dict, Optional

import pytest

import zephyrex.logic.AbstractLogicManager.manager as manager_module
from zephyrex.logic.BLL_Auth import TeamManager
from zephyrex.testing.factories import create_user


class _Cache:
    """Every table cached, in a dict; ``fail`` makes every call raise."""

    def __init__(self) -> None:
        self.rows: Dict[str, Dict[str, Any]] = {}
        self.fail = False

    def caches(self, table: str) -> bool:
        return True

    def _check(self) -> None:
        if self.fail:
            raise ConnectionError("valkey down")

    async def get_by_id(self, table: str, entity_id: str) -> Optional[Dict[str, Any]]:
        self._check()
        return self.rows.get(f"{table}:{entity_id}")

    async def get_by_field(self, table: str, field: str, value: str) -> Any:
        self._check()
        return None

    async def put(
        self, table: str, entity_id: str, data: Dict[str, Any], index: Any = None
    ) -> None:
        self._check()
        self.rows[f"{table}:{entity_id}"] = dict(data)

    async def invalidate(self, table: str, entity_id: str, index: Any = None) -> None:
        self._check()
        self.rows.pop(f"{table}:{entity_id}", None)


@pytest.fixture
def cache(monkeypatch: pytest.MonkeyPatch) -> _Cache:
    installed = _Cache()
    monkeypatch.setattr(manager_module, "_entity_cache", installed)
    return installed


def _teams(server: Any, model_registry: Any) -> TeamManager:
    owner = create_user(server)
    return TeamManager(requester_id=owner.id, model_registry=model_registry)


def _cached(cache: _Cache, manager: TeamManager, team_id: str) -> Any:
    return cache.rows.get(f"{manager.DB.__tablename__}:{team_id}")


def test_a_created_row_is_cached(
    server: Any, model_registry: Any, cache: _Cache
) -> None:
    teams = _teams(server, model_registry)
    team = teams.create(name="cached-on-create")
    assert _cached(cache, teams, team.id)["name"] == "cached-on-create"


def test_a_read_row_is_cached(server: Any, model_registry: Any, cache: _Cache) -> None:
    teams = _teams(server, model_registry)
    team = teams.create(name="cached-on-read")
    cache.rows.clear()
    teams.get(id=team.id)
    assert _cached(cache, teams, team.id)["name"] == "cached-on-read"


def test_a_written_row_is_cached_as_written(
    server: Any, model_registry: Any, cache: _Cache
) -> None:
    teams = _teams(server, model_registry)
    team = teams.create(name="before-write")
    teams.update(id=team.id, description="after write")
    assert _cached(cache, teams, team.id)["description"] == "after write"


def test_a_failing_cache_never_fails_the_operation(
    server: Any, model_registry: Any, cache: _Cache
) -> None:
    teams = _teams(server, model_registry)
    cache.fail = True
    team = teams.create(name="cache-down")
    assert teams.update(id=team.id, description="still written").description == (
        "still written"
    )
    assert teams.get(id=team.id).name == "cache-down"
    assert _cached(cache, teams, team.id) is None
