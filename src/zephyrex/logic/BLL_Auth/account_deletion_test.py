# SPDX-License-Identifier: AGPL-3.0-or-later
"""Every account deletion ends the account's access and tells every
registered handler, whichever path deleted it: a user deleting themselves,
ROOT or SYSTEM deleting anyone (SCIM, admin tooling), or a path that deletes
through the database layer and reports it."""

from __future__ import annotations

from typing import Any, Dict, Iterator, List, Optional, Set

import pytest
from fastapi import HTTPException

import zephyrex.logic.AbstractLogicManager.manager as manager_module
from zephyrex.lib.Environment import env
from zephyrex.logic.BLL_Auth import (
    UserManager,
    UserModel,
    account_deleted,
    on_account_deleted,
)
from zephyrex.logic.BLL_Auth import account_deletion
from zephyrex.testing.factories import create_user


@pytest.fixture(autouse=True)
def _own_handlers() -> Iterator[None]:
    """Each test's handlers only, the registered ones put back after."""
    saved = list(account_deletion._handlers)
    account_deletion._handlers.clear()
    try:
        yield
    finally:
        account_deletion._handlers[:] = saved


class _Recorder:
    """An idempotent handler: what it erased, and how often it was told."""

    def __init__(self) -> None:
        self.calls: List[str] = []
        self.erased: Set[str] = set()

    def __call__(self, user_id: str, model_registry: Any) -> None:
        self.calls.append(user_id)
        self.erased.add(user_id)


def _sessions_of(model_registry: Any, user_id: str) -> List[Any]:
    from zephyrex.extensions.auth_session.BLL_Session import SessionModel

    Session = SessionModel.DB(model_registry.DB.manager.Base)
    return list(
        Session.list(
            requester_id=env("ROOT_ID"),
            model_registry=model_registry,
            filters=[Session.user_id == user_id],
            return_type="dto",
            override_dto=SessionModel,
        )
        or []
    )


def _is_deleted(model_registry: Any, user_id: str) -> bool:
    User = UserModel.DB(model_registry.DB.manager.Base)
    live = User.list(
        requester_id=env("ROOT_ID"),
        model_registry=model_registry,
        filters=[User.id == user_id, User.deleted_at.is_(None)],
    )
    return not live


def test_registering_twice_keeps_one_entry() -> None:
    recorder = _Recorder()
    on_account_deleted(recorder)
    on_account_deleted(recorder)
    account_deleted("someone", None)
    assert recorder.calls == ["someone"]


def test_a_self_deletion_fires_every_handler_once(
    server: Any, model_registry: Any
) -> None:
    first, second = _Recorder(), _Recorder()
    on_account_deleted(first)
    on_account_deleted(second)
    user = create_user(server)
    UserManager(requester_id=user.id, model_registry=model_registry).delete()
    assert _is_deleted(model_registry, user.id)
    assert first.calls == [user.id] and second.calls == [user.id]


def test_a_database_layer_deletion_that_reports_ends_access(
    server: Any, model_registry: Any
) -> None:
    """SCIM's path: the row deleted as ROOT through the database layer, then
    reported. The handlers run, and every session the account had is
    revoked."""
    recorder = _Recorder()
    on_account_deleted(recorder)
    user = create_user(server)
    assert any(not s.revoked for s in _sessions_of(model_registry, user.id))
    User = UserModel.DB(model_registry.DB.manager.Base)
    User.delete(
        requester_id=env("ROOT_ID"),
        model_registry=model_registry,
        filters=[User.id == user.id],
    )
    account_deleted(user.id, model_registry)
    assert recorder.calls == [user.id]
    assert all(s.revoked for s in _sessions_of(model_registry, user.id))


def test_a_failing_handler_does_not_stop_the_others() -> None:
    before, after = _Recorder(), _Recorder()

    def broken(user_id: str, model_registry: Any) -> None:
        raise RuntimeError("the eraser's store is down")

    on_account_deleted(before)
    on_account_deleted(broken)
    on_account_deleted(after)
    account_deleted("someone", None)
    assert before.calls == ["someone"] and after.calls == ["someone"]


def test_a_second_report_changes_nothing_for_an_idempotent_handler() -> None:
    recorder = _Recorder()
    on_account_deleted(recorder)
    account_deleted("someone", None)
    erased = set(recorder.erased)
    account_deleted("someone", None)
    assert recorder.erased == erased == {"someone"}
    assert recorder.calls == ["someone", "someone"]


@pytest.mark.parametrize("deleter", ["ROOT_ID", "SYSTEM_ID"])
def test_root_and_system_delete_any_account(
    server: Any, model_registry: Any, deleter: str
) -> None:
    recorder = _Recorder()
    on_account_deleted(recorder)
    user = create_user(server)
    UserManager(requester_id=env(deleter), model_registry=model_registry).delete(
        id=user.id
    )
    assert _is_deleted(model_registry, user.id)
    assert recorder.calls == [user.id]


def test_a_user_cannot_delete_another_account(server: Any, model_registry: Any) -> None:
    recorder = _Recorder()
    on_account_deleted(recorder)
    attacker, victim = create_user(server), create_user(server)
    with pytest.raises(HTTPException) as refused:
        UserManager(requester_id=attacker.id, model_registry=model_registry).delete(
            id=victim.id
        )
    assert refused.value.status_code == 403
    assert not _is_deleted(model_registry, victim.id)
    assert recorder.calls == []


class _DictEntityCache:
    """The entity cache's interface, in a dict (as Valkey would hold it)."""

    def __init__(self) -> None:
        self.rows: Dict[str, Dict[str, Any]] = {}

    def caches(self, table: str) -> bool:
        return table == "user"

    async def get_by_id(self, table: str, entity_id: str) -> Optional[Dict[str, Any]]:
        return self.rows.get(f"{table}:{entity_id}")

    async def get_by_field(self, table: str, field: str, value: str) -> Any:
        return None

    async def put(
        self, table: str, entity_id: str, data: Dict[str, Any], index: Any = None
    ) -> None:
        self.rows[f"{table}:{entity_id}"] = dict(data)

    async def invalidate(self, table: str, entity_id: str, index: Any = None) -> None:
        self.rows.pop(f"{table}:{entity_id}", None)


def test_a_deleted_account_s_token_is_refused_with_the_entity_cache(
    server: Any, model_registry: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The cached row answered verify_token for up to its TTL after the
    account was deleted: deletion now evicts it."""
    cache = _DictEntityCache()
    monkeypatch.setattr(manager_module, "_entity_cache", cache)
    user = create_user(server)
    assert UserManager.verify_token(user.jwt, model_registry)["id"] == user.id
    assert f"user:{user.id}" in cache.rows
    UserManager(requester_id=user.id, model_registry=model_registry).delete()
    with pytest.raises(HTTPException) as refused:
        UserManager.verify_token(user.jwt, model_registry)
    assert refused.value.status_code == 401


def test_a_stale_cached_row_of_a_deleted_account_is_refused(
    server: Any, model_registry: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = _DictEntityCache()
    monkeypatch.setattr(manager_module, "_entity_cache", cache)
    user = create_user(server)
    UserManager.verify_token(user.jwt, model_registry)
    cache.rows[f"user:{user.id}"]["deleted_at"] = "2026-12-04T00:00:00+00:00"
    with pytest.raises(HTTPException) as refused:
        UserManager.verify_token(user.jwt, model_registry)
    assert refused.value.status_code == 401
