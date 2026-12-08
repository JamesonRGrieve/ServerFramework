# SPDX-License-Identifier: AGPL-3.0-or-later
"""A rotation names the key as the client read it.

The key is named in the body, not the path, so no version was bound and a
stale If-Match was accepted. Now a stale one is 412 with the key as it
stands, and nothing is issued or revoked; without an If-Match a rotation
applies as before."""

from typing import Any, Dict

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.auth_api_keys.BLL_Auth_APIKeys import (
    APIKeyManager,
    APIKeyModel,
)
from zephyrex.extensions.auth_api_keys.EXT_Auth_APIKeys import EXT_Auth_APIKeys
from zephyrex.logic.RootAccess import live_rows
from zephyrex.testing.factories import current_if_match

API_KEYS = "/v1/auth/api-keys"
STALE = '"2000-01-01T00:00:00"'


def _bearer(user: Any, **extra: str) -> Dict[str, str]:
    return {"Authorization": f"Bearer {user.jwt}", **extra}


class TestAStaleRotationIssuesNothing(ExtensionServerMixin):
    extension_class = EXT_Auth_APIKeys

    def _issue(self, model_registry: Any, user: Any) -> Any:
        manager = APIKeyManager(requester_id=user.id, model_registry=model_registry)
        return manager.issue_key(name="to rotate")

    def _live_ids(self, model_registry: Any, user: Any) -> set[str]:
        """The user's keys that are not revoked."""
        return {
            str(k.id)
            for k in live_rows(
                APIKeyModel,
                model_registry,
                where=lambda db: [db.user_id == user.id, db.is_revoked.is_(False)],
            )
        }

    def test_a_stale_rotation_leaves_the_key(self, server, model_registry, admin_a):
        issued = self._issue(model_registry, admin_a)
        before = self._live_ids(model_registry, admin_a)
        stale = server.post(
            f"{API_KEYS}/rotate",
            json={"key_id": issued.id},
            headers=_bearer(admin_a, **{"If-Match": STALE}),
        )
        assert stale.status_code == 412, stale.text
        assert stale.json()["current"]["id"] == issued.id
        assert self._live_ids(model_registry, admin_a) == before

    def test_the_key_as_read_rotates(self, server, model_registry, admin_a):
        issued = self._issue(model_registry, admin_a)
        read = current_if_match(server, f"{API_KEYS}/{issued.id}", _bearer(admin_a))
        rotated = server.post(
            f"{API_KEYS}/rotate",
            json={"key_id": issued.id},
            headers=_bearer(admin_a, **read),
        )
        assert rotated.status_code == 200, rotated.text
        assert rotated.json()["id"] != issued.id

    def test_without_if_match_a_rotation_applies(self, server, model_registry, admin_a):
        issued = self._issue(model_registry, admin_a)
        rotated = server.post(
            f"{API_KEYS}/rotate", json={"key_id": issued.id}, headers=_bearer(admin_a)
        )
        assert rotated.status_code == 200, rotated.text
