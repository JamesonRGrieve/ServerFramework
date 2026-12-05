# SPDX-License-Identifier: AGPL-3.0-or-later
"""A revoked session is refused even when its cached "valid" entry survived
the revocation (a failed cache delete), in this worker and in others; a
forged tombstone only costs a database read."""

from __future__ import annotations

import hashlib
from typing import Any, Dict, Iterator, List, Optional

import pytest
from fastapi import HTTPException

import zephyrex.logic.AbstractLogicManager.manager as manager_module
import zephyrex.logic.SessionRevocation as revocation
from zephyrex.logic.BLL_Auth import UserManager
from zephyrex.logic.BLL_Auth._shared import _session_hooks
from zephyrex.logic.SessionRevocation import (
    TOMBSTONE_TABLE,
    mark_session_revoked,
    session_revoked,
)


class _StickyCache:
    """An entity cache whose deletes fail silently (the Valkey blip), and
    whose writes can be made to fail too."""

    def __init__(self) -> None:
        self.rows: Dict[str, Dict[str, Any]] = {}
        self.index: Dict[str, str] = {}
        self.writes_fail = False

    def caches(self, table: str) -> bool:
        return True

    async def get_by_id(self, table: str, entity_id: str) -> Optional[Dict[str, Any]]:
        return self.rows.get(f"{table}:{entity_id}")

    async def get_by_field(self, table: str, field: str, value: str) -> Any:
        entity_id = self.index.get(f"{table}:{field}:{value}")
        return self.rows.get(f"{table}:{entity_id}") if entity_id else None

    async def put(
        self, table: str, entity_id: str, data: Dict[str, Any], index: Any = None
    ) -> None:
        if self.writes_fail:
            raise ConnectionError("valkey write timed out")
        self.rows[f"{table}:{entity_id}"] = dict(data)
        for field, value in (index or {}).items():
            self.index[f"{table}:{field}:{value}"] = entity_id

    async def invalidate(self, table: str, entity_id: str, index: Any = None) -> None:
        return None  # the delete that did not happen


@pytest.fixture
def cache(monkeypatch: pytest.MonkeyPatch) -> _StickyCache:
    installed = _StickyCache()
    monkeypatch.setattr(manager_module, "_entity_cache", installed)
    monkeypatch.setattr(revocation, "_revoked_here", {})
    return installed


@pytest.fixture
def db_says_revoked() -> Iterator[List[str]]:
    """The auth_session enforce hook: every session it is asked about is
    revoked in the database. Records each time it is asked."""
    asked: List[str] = []
    saved = _session_hooks["enforce_not_revoked"]

    def enforce(payload: Dict[str, Any], model_registry: Any, db: Any) -> None:
        asked.append(payload["jti"])
        raise HTTPException(status_code=401, detail="Session revoked")

    _session_hooks["enforce_not_revoked"] = enforce
    try:
        yield asked
    finally:
        _session_hooks["enforce_not_revoked"] = saved


def _cached_valid(cache: _StickyCache, session_key: str) -> None:
    cache.rows[f"session:{session_key}"] = {"session_key": session_key, "valid": True}
    cache.index[f"session:session_key:{session_key}"] = session_key


def _forget_this_process() -> None:
    """Another worker: it never saw the revocation itself."""
    revocation._revoked_here.clear()


def test_a_revoked_session_with_a_stale_cache_entry_is_refused(
    cache: _StickyCache, db_says_revoked: List[str]
) -> None:
    _cached_valid(cache, "sess-a")
    mark_session_revoked("sess-a")
    _forget_this_process()  # read from another worker: only the tombstone
    with pytest.raises(HTTPException) as refused:
        UserManager._enforce_session_not_revoked({"jti": "sess-a"}, None)
    assert refused.value.status_code == 401
    assert db_says_revoked == ["sess-a"]


def test_the_revoking_worker_refuses_even_when_the_tombstone_was_not_written(
    cache: _StickyCache, db_says_revoked: List[str]
) -> None:
    _cached_valid(cache, "sess-b")
    cache.writes_fail = True
    mark_session_revoked("sess-b")  # never raises
    assert f"{TOMBSTONE_TABLE}:" not in "".join(cache.rows)
    with pytest.raises(HTTPException):
        UserManager._enforce_session_not_revoked({"jti": "sess-b"}, None)


def test_the_tombstone_names_no_raw_session_key(cache: _StickyCache) -> None:
    mark_session_revoked("sess-secret-key")
    names = [name for name in cache.rows if name.startswith(TOMBSTONE_TABLE)]
    digest = hashlib.sha256(b"sess-secret-key").hexdigest()
    assert names == [f"{TOMBSTONE_TABLE}:{digest}"]
    assert all("sess-secret-key" not in name for name in cache.rows)


def test_a_forged_tombstone_counts_for_nothing(cache: _StickyCache) -> None:
    digest = hashlib.sha256(b"sess-c").hexdigest()
    cache.rows[f"{TOMBSTONE_TABLE}:{digest}"] = {"tag": "00" * 32}
    assert not session_revoked("sess-c")
    cache.rows[f"{TOMBSTONE_TABLE}:{digest}"] = {"tag": "not hex"}
    assert not session_revoked("sess-c")


def test_a_tombstone_is_bound_to_its_session(cache: _StickyCache) -> None:
    """A real tombstone copied under another session's digest is forged."""
    mark_session_revoked("sess-d")
    _forget_this_process()
    real = cache.rows[f"{TOMBSTONE_TABLE}:{hashlib.sha256(b'sess-d').hexdigest()}"]
    other = hashlib.sha256(b"sess-e").hexdigest()
    cache.rows[f"{TOMBSTONE_TABLE}:{other}"] = dict(real)
    assert session_revoked("sess-d")
    assert not session_revoked("sess-e")


def test_a_live_session_still_uses_its_cached_entry(
    cache: _StickyCache, db_says_revoked: List[str]
) -> None:
    """No tombstone: the cache hit stands and the database is not asked."""
    _cached_valid(cache, "sess-live")
    UserManager._enforce_session_not_revoked({"jti": "sess-live"}, None)
    assert db_says_revoked == []


def test_the_local_mark_expires(
    cache: _StickyCache, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache.writes_fail = True
    mark_session_revoked("sess-old")
    assert session_revoked("sess-old")
    revocation._revoked_here["sess-old"] = 0.0
    assert not session_revoked("sess-old")


def test_without_an_entity_cache_only_this_process_knows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(manager_module, "_entity_cache", None)
    monkeypatch.setattr(revocation, "_revoked_here", {})
    mark_session_revoked("sess-f")
    assert session_revoked("sess-f")
    assert not session_revoked("sess-g")
