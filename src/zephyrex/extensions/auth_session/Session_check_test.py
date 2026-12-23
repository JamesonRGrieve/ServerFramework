# SPDX-License-Identifier: AGPL-3.0-or-later
"""The revocation check reads the bound session row itself: three columns
by ``session_key``, live rows only (RPG, 2026-12-23: the generic ROOT
``get`` it replaced was 13% of an authenticated GET's CPU). Every outcome
is checked against real rows."""

import uuid
from datetime import datetime, timezone
from typing import Any

import pytest
from fastapi import HTTPException
from sqlalchemy import update

from zephyrex.extensions.auth_session.BLL_Session import (
    SessionModel,
    enforce_not_revoked,
    issue_session,
)
from zephyrex.logic.BLL_Auth import PendingSessionError
from zephyrex.testing.factories import create_user


@pytest.fixture
def session_key(server: Any, model_registry: Any) -> str:
    user = create_user(server)
    return issue_session(user_id=user.id, model_registry=model_registry)


def _set(model_registry: Any, session_key: str, **values: Any) -> None:
    sessions = SessionModel.DB(model_registry.DB.manager.Base)
    db = model_registry.DB.session()
    try:
        db.execute(
            update(sessions).where(sessions.session_key == session_key).values(**values)
        )
        db.commit()
    finally:
        db.close()


def _check(model_registry: Any, session_key: str) -> None:
    enforce_not_revoked({"jti": session_key}, model_registry)


def test_a_live_session_passes(model_registry, session_key):
    _check(model_registry, session_key)


@pytest.mark.parametrize(
    "values",
    [
        {"revoked": True},
        {"is_active": False},
        {"deleted_at": datetime.now(timezone.utc)},
    ],
    ids=["revoked", "inactive", "deleted"],
)
def test_a_session_ended_any_way_is_refused(model_registry, session_key, values):
    _set(model_registry, session_key, **values)
    with pytest.raises(HTTPException) as refused:
        _check(model_registry, session_key)
    assert refused.value.status_code == 401


def test_a_session_awaiting_approval_is_held(model_registry, session_key):
    _set(model_registry, session_key, pending_state="awaiting_approval")
    with pytest.raises(PendingSessionError):
        _check(model_registry, session_key)


def test_a_key_with_no_session_is_refused(model_registry):
    with pytest.raises(HTTPException) as refused:
        _check(model_registry, uuid.uuid4().hex)
    assert refused.value.status_code == 401
