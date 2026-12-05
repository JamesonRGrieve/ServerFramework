# SPDX-License-Identifier: AGPL-3.0-or-later
"""The entity cache's requester entry follows every write to the user's row.

The entry (table ``REQUESTER_CACHE_TABLE``, which ``EXT_DatabaseMemory``
configures) is written by manager construction and ``verify_token``, but a
manager's own cache upkeep goes by the users table's own name, so no write
ever evicted it: a user deactivated by ROOT kept passing ``verify_token``
for the entry's TTL (600 s), and managers kept the old row."""

from __future__ import annotations

from typing import Any, Dict, Optional

import pytest
from fastapi import HTTPException

import zephyrex.logic.AbstractLogicManager.manager as manager_module
from zephyrex.lib.Environment import env
from zephyrex.logic.AbstractLogicManager import REQUESTER_CACHE_TABLE
from zephyrex.logic.BLL_Auth import UserManager
from zephyrex.testing.factories import create_user


class _ConfiguredCache:
    """The entity cache as production configures it: only the configured
    table names are cached (``ValkeyEntityCache.caches`` / ``put``)."""

    def __init__(self) -> None:
        self.rows: Dict[str, Dict[str, Any]] = {}

    def caches(self, table: str) -> bool:
        return table == REQUESTER_CACHE_TABLE

    async def get_by_id(self, table: str, entity_id: str) -> Optional[Dict[str, Any]]:
        return self.rows.get(f"{table}:{entity_id}")

    async def get_by_field(self, table: str, field: str, value: str) -> Any:
        return None

    async def put(
        self, table: str, entity_id: str, data: Dict[str, Any], index: Any = None
    ) -> None:
        if self.caches(table):
            self.rows[f"{table}:{entity_id}"] = dict(data)

    async def invalidate(self, table: str, entity_id: str, index: Any = None) -> None:
        self.rows.pop(f"{table}:{entity_id}", None)


@pytest.fixture
def cache(monkeypatch: pytest.MonkeyPatch) -> _ConfiguredCache:
    installed = _ConfiguredCache()
    monkeypatch.setattr(manager_module, "_entity_cache", installed)
    return installed


def test_a_deactivated_user_s_token_is_refused_at_once(
    server: Any, model_registry: Any, cache: _ConfiguredCache
) -> None:
    user = create_user(server)
    assert UserManager.verify_token(user.jwt, model_registry)["id"] == user.id
    assert f"{REQUESTER_CACHE_TABLE}:{user.id}" in cache.rows

    UserManager(requester_id=env("ROOT_ID"), model_registry=model_registry).update(
        id=user.id, active=False
    )

    assert f"{REQUESTER_CACHE_TABLE}:{user.id}" not in cache.rows
    with pytest.raises(HTTPException) as refused:
        UserManager.verify_token(user.jwt, model_registry)
    assert refused.value.status_code == 401


def test_a_manager_built_after_a_write_sees_the_written_row(
    server: Any, model_registry: Any, cache: _ConfiguredCache
) -> None:
    user = create_user(server)
    first = UserManager(requester_id=user.id, model_registry=model_registry)
    assert f"{REQUESTER_CACHE_TABLE}:{user.id}" in cache.rows
    first.update(id=user.id, display_name="Written Since")
    later = UserManager(requester_id=user.id, model_registry=model_registry)
    assert getattr(later.requester, "display_name", None) == "Written Since"


def test_a_write_to_another_table_leaves_the_entry(
    server: Any, model_registry: Any, cache: _ConfiguredCache
) -> None:
    """Only the users table's writes evict: a team write keeps its creator's
    cached requester."""
    from zephyrex.logic.BLL_Auth import TeamManager

    user = create_user(server)
    teams = TeamManager(requester_id=user.id, model_registry=model_registry)
    team = teams.create(name="kept-entry-team")
    assert f"{REQUESTER_CACHE_TABLE}:{user.id}" in cache.rows
    teams.update(id=team.id, description="written")
    assert f"{REQUESTER_CACHE_TABLE}:{user.id}" in cache.rows
