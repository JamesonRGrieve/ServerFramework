# SPDX-License-Identifier: AGPL-3.0-or-later
"""An audit entry, once written, is never changed or removed through the
manager, ROOT's included.

Regression (ext audit S4): ``AuditLogManager`` inherited the generic
``update``/``delete`` (and an ``Update`` schema with ``success`` and
``error_message``), so any code path holding a manager could rewrite a
failed action as a success, or remove the entry outright."""

import uuid
from pathlib import Path
from typing import Any, Iterator

import pytest
from fastapi import HTTPException

from zephyrex.extensions.meta_logging.BLL_Meta_Logging import (
    AuditLogManager,
    AuditLogModel,
)
from zephyrex.lib.Environment import env


@pytest.fixture(scope="module")
def model_registry(request, tmp_path_factory: pytest.TempPathFactory) -> Iterator[Any]:
    from zephyrex.pydantic2.sqlalchemy import prepare_test_registry
    from zephyrex.testing.apps import build_for

    database_dir: Path = tmp_path_factory.mktemp("audit_append_only_db")
    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setenv("DATABASE_PATH", str(database_dir))
        prepare_test_registry()
        app = build_for(
            request,
            db_prefix=f"test.audit_append.{uuid.uuid4().hex[:8]}",
            extensions="meta_logging",
        )
    yield app.state.model_registry


@pytest.fixture
def entry(model_registry: Any) -> Any:
    manager = AuditLogManager(
        requester_id=env("ROOT_ID"), model_registry=model_registry
    )
    return manager.log_audit_event(
        AuditLogModel.Create(
            user_id="user-1",
            action="delete_account",
            resource_type="user",
            resource_id="user-2",
            success=False,
            error_message="denied",
        )
    )


def _root(model_registry: Any) -> AuditLogManager:
    return AuditLogManager(requester_id=env("ROOT_ID"), model_registry=model_registry)


def test_an_entry_is_not_rewritten(model_registry: Any, entry: Any) -> None:
    manager = _root(model_registry)
    with pytest.raises(HTTPException) as refused:
        manager.update(entry.id, success=True, error_message=None)
    assert refused.value.status_code == 405
    with pytest.raises(HTTPException):
        manager.batch_update([{"id": entry.id, "success": True}])
    stored = manager.get(id=entry.id)
    assert stored.success is False and stored.error_message == "denied"


def test_an_entry_is_not_removed(model_registry: Any, entry: Any) -> None:
    manager = _root(model_registry)
    with pytest.raises(HTTPException) as refused:
        manager.delete(entry.id)
    assert refused.value.status_code == 405
    with pytest.raises(HTTPException):
        manager.batch_delete([entry.id])
    assert manager.get(id=entry.id).action == "delete_account"
