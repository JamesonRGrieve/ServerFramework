# SPDX-License-Identifier: AGPL-3.0-or-later
"""``touch``: a bookkeeping write that makes no new version.

Exercised on an API key, whose ``last_used_at`` is declared bookkeeping.
The conditional form (``increasing``) is exercised on a WebAuthn counter in
``extensions/webauthn_consumer/Ceremonies_test.py``.
"""

from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from fastapi import HTTPException

from zephyrex.database.AbstractDatabaseEntity import changed_fields
from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.auth_api_keys.BLL_Auth_APIKeys import (
    APIKeyManager,
    APIKeyModel,
)
from zephyrex.extensions.auth_api_keys.EXT_Auth_APIKeys import EXT_Auth_APIKeys
from zephyrex.lib.Environment import env


class TestTouch(ExtensionServerMixin):
    extension_class = EXT_Auth_APIKeys

    @staticmethod
    def _keys(model_registry: Any) -> Any:
        return APIKeyModel.DB(model_registry.DB.manager.Base)

    def _key(self, model_registry: Any, owner_id: str) -> str:
        issued = APIKeyManager(
            requester_id=owner_id, model_registry=model_registry
        ).issue_key(name="touched")
        return str(issued.id)

    def _row(self, model_registry: Any, key_id: str) -> Any:
        return self._keys(model_registry).get(
            requester_id=env("ROOT_ID"),
            model_registry=model_registry,
            id=key_id,
            return_type="dict",
            include_deleted=True,
        )

    def _touch(self, model_registry: Any, key_id: str, **options: Any) -> bool:
        options.setdefault("requester_id", env("ROOT_ID"))
        options.setdefault("values", {"last_used_at": datetime.now(timezone.utc)})
        return bool(
            self._keys(model_registry).touch(
                model_registry=model_registry, id=key_id, **options
            )
        )

    def test_it_writes_the_value_and_keeps_the_version(self, model_registry, admin_a):
        key_id = self._key(model_registry, admin_a.id)
        before = self._row(model_registry, key_id)
        stamp = datetime.now(timezone.utc) + timedelta(minutes=1)
        assert self._touch(model_registry, key_id, values={"last_used_at": stamp})
        after = self._row(model_registry, key_id)
        written = after["last_used_at"]
        if isinstance(written, str):  # a dict row carries it as ISO text
            written = datetime.fromisoformat(written)
        assert written.replace(tzinfo=None) == stamp.replace(tzinfo=None)
        assert after["updated_at"] == before["updated_at"]
        assert after["updated_by_user_id"] == before["updated_by_user_id"]

    def test_a_column_not_declared_bookkeeping_is_refused(
        self, model_registry, admin_a
    ):
        key_id = self._key(model_registry, admin_a.id)
        for values in ({"name": "renamed"}, {"is_revoked": True}, {"nope": 1}):
            with pytest.raises(ValueError, match="not declared bookkeeping"):
                self._touch(model_registry, key_id, values=values)
        row = self._row(model_registry, key_id)
        assert row["name"] == "touched" and row["is_revoked"] is False

    def test_only_the_server_may_touch(self, model_registry, admin_a):
        key_id = self._key(model_registry, admin_a.id)
        with pytest.raises(HTTPException) as refused:
            self._touch(model_registry, key_id, requester_id=admin_a.id)
        assert refused.value.status_code == 403
        assert self._row(model_registry, key_id)["last_used_at"] is None

    def test_a_deleted_or_missing_row_is_not_written(self, model_registry, admin_a):
        key_id = self._key(model_registry, admin_a.id)
        self._keys(model_registry).delete(
            requester_id=env("ROOT_ID"), model_registry=model_registry, id=key_id
        )
        assert not self._touch(model_registry, key_id)
        assert self._row(model_registry, key_id)["last_used_at"] is None
        assert not self._touch(model_registry, "no-such-key")

    def test_increasing_must_name_a_written_column(self, model_registry, admin_a):
        key_id = self._key(model_registry, admin_a.id)
        with pytest.raises(ValueError, match="increasing"):
            self._touch(model_registry, key_id, increasing="sign_count")


def test_changed_fields_keeps_only_what_differs() -> None:
    stored = {"email": "a@example.com", "groups": ["x"], "seen": None}
    assert changed_fields(
        stored, {"email": "a@example.com", "groups": ["x", "y"], "seen": None}
    ) == {"groups": ["x", "y"]}


def test_changed_fields_compares_timestamps_in_utc() -> None:
    aware = datetime(2026, 1, 1, 12, tzinfo=timezone.utc)
    stored = {"not_after": aware.replace(tzinfo=None)}  # as the column holds it
    assert changed_fields(stored, {"not_after": aware}) == {}
    later = aware + timedelta(seconds=1)
    assert changed_fields(stored, {"not_after": later}) == {"not_after": later}
