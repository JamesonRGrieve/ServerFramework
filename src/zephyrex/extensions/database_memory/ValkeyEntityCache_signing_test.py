# SPDX-License-Identifier: AGPL-3.0-or-later
"""The entity cache trusts only what this app wrote to it.

Whoever else can write the Valkey (a shared instance, another app on the
host) could plant a session marker ``{"valid": true}`` (the revocation check
skips the database on a hit), a user row (a deactivated user active again),
or an index entry pointing an email at another user's id. Every value and
index entry is now signed under its key (zephyrex.lib.SignedValues); one
that does not verify is a miss, so the database answers."""

from __future__ import annotations

import json
from typing import Any, List

import pytest
from fastapi import HTTPException

from zephyrex.extensions.database_memory.ValkeyEntityCache import ValkeyEntityCache
from zephyrex.extensions.database_memory.ValkeyEntityCache_test import Store
from zephyrex.logic.AbstractLogicManager import manager as logic_manager
from zephyrex.logic.BLL_Auth import _shared as auth_shared
from zephyrex.logic.BLL_Auth.user import UserManager


def cache_over(store: Store) -> ValkeyEntityCache:
    cache = ValkeyEntityCache(store)
    cache.configure_entity("user", index_fields={"email"})
    cache.configure_entity("session", ttl=15, index_fields={"session_key"})
    return cache


def plant(store: Store, key: str, value: Any) -> None:
    """A value written straight into Valkey, unsigned, by someone else."""
    store.values[key] = (
        value if isinstance(value, str) else json.dumps(value)
    ).encode()


async def test_signed_values_round_trip():
    store = Store()
    cache = cache_over(store)
    await cache.put("user", "u1", {"id": "u1", "active": True}, {"email": "a@b.c"})
    assert await cache.get_by_id("user", "u1") == {"id": "u1", "active": True}
    assert await cache.get_by_field("user", "email", "a@b.c") == "u1"
    assert await cache.get_by_field_full("user", "email", "a@b.c") == {
        "id": "u1",
        "active": True,
    }
    # Stored signed, not as the bare JSON or id.
    assert store.values["entity:user:u1"] != b'{"id": "u1", "active": true}'
    assert store.values["idx:user:email:a@b.c"] != b"u1"


async def test_a_planted_user_row_is_a_miss():
    store = Store()
    plant(store, "entity:user:u1", {"id": "u1", "active": True})
    assert await cache_over(store).get_by_id("user", "u1") is None


async def test_a_planted_index_entry_is_a_miss():
    """An email pointed at another user's id is not followed."""
    store = Store()
    cache = cache_over(store)
    await cache.put("user", "victim", {"id": "victim"})
    plant(store, "idx:user:email:attacker@x.y", "victim")
    assert await cache.get_by_field("user", "email", "attacker@x.y") is None
    assert await cache.get_by_field_full("user", "email", "attacker@x.y") is None


async def test_a_signed_value_moved_to_another_key_is_a_miss():
    store = Store()
    cache = cache_over(store)
    await cache.put("user", "u1", {"id": "u1"}, {"email": "a@b.c"})
    store.values["entity:user:u2"] = store.values["entity:user:u1"]
    store.values["idx:user:email:x@y.z"] = store.values["idx:user:email:a@b.c"]
    assert await cache.get_by_id("user", "u2") is None
    assert await cache.get_by_field("user", "email", "x@y.z") is None


def test_a_planted_session_marker_still_runs_the_revocation_check(monkeypatch):
    """The revocation check skips the database on a cached marker: a planted
    one must not count, so the check runs and refuses the revoked session."""
    store = Store()
    plant(store, "idx:session:session_key:revoked-key", "revoked-key")
    plant(
        store,
        "entity:session:revoked-key",
        {"session_key": "revoked-key", "valid": True},
    )
    monkeypatch.setattr(logic_manager, "_entity_cache", cache_over(store))
    checked: List[str] = []

    def database_check(payload: Any, model_registry: Any, db: Any) -> None:
        checked.append(payload["jti"])
        raise HTTPException(status_code=401, detail="Session revoked")

    monkeypatch.setitem(
        auth_shared._session_hooks, "enforce_not_revoked", database_check
    )
    with pytest.raises(HTTPException) as refused:
        UserManager._enforce_session_not_revoked({"jti": "revoked-key"}, None)
    assert refused.value.status_code == 401
    assert checked == ["revoked-key"]


def test_a_marker_this_app_wrote_still_spares_the_database(monkeypatch):
    store = Store()
    cache = cache_over(store)
    logic_manager._cache_sync_run(
        cache.put(
            "session",
            "good-key",
            {"session_key": "good-key", "valid": True},
            {"session_key": "good-key"},
        )
    )
    monkeypatch.setattr(logic_manager, "_entity_cache", cache)
    checked: List[str] = []
    monkeypatch.setitem(
        auth_shared._session_hooks,
        "enforce_not_revoked",
        lambda payload, model_registry, db: checked.append(payload["jti"]),
    )
    UserManager._enforce_session_not_revoked({"jti": "good-key"}, None)
    assert checked == []
