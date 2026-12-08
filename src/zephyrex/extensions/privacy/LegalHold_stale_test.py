# SPDX-License-Identifier: AGPL-3.0-or-later
"""A legal-hold release names the hold as ROOT read it.

The path names the user, and LegalHoldManager has no table of its own, so
no version was bound and a stale If-Match was accepted. The release now
checks it against the user's active hold: a stale one is 412 with the hold
as it stands, and the hold stays. Without an If-Match a release applies as
before."""

from typing import Any, Dict, Optional

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.privacy import BLL_Retention
from zephyrex.extensions.privacy.EXT_Privacy import EXT_Privacy
from zephyrex.lib.Environment import env
from zephyrex.logic.BLL_Auth import UserManager
from zephyrex.testing.factories import create_user

STALE = '"2000-01-01T00:00:00"'


class TestAStaleReleaseKeepsTheHold(ExtensionServerMixin):
    extension_class = EXT_Privacy

    @staticmethod
    def _root(server: Any, if_match: Optional[str] = None) -> Dict[str, str]:
        token = UserManager.generate_jwt_token(
            user_id=env("ROOT_ID"),
            email="root@example.test",
            timezone_str="UTC",
            model_registry=server.app.state.model_registry,
        )
        headers = {"Authorization": f"Bearer {token}"}
        if if_match is not None:
            headers["If-Match"] = if_match
        return headers

    def _held(self, server: Any) -> tuple[str, Dict[str, Any]]:
        user = create_user(server)
        placed = server.post(
            f"/v1/privacy/legal-hold/{user.id}",
            json={"reason": "subpoena"},
            headers=self._root(server),
        )
        assert placed.status_code == 200, placed.text
        return user.id, dict(placed.json())

    def _still_held(self, server: Any, user_id: str) -> bool:
        return user_id in BLL_Retention.held_user_ids(server.app.state.model_registry)

    def test_a_stale_release_keeps_the_hold(self, server):
        user_id, _ = self._held(server)
        stale = server.post(
            f"/v1/privacy/legal-hold/{user_id}/release",
            json={"reason": "closed"},
            headers=self._root(server, STALE),
        )
        assert stale.status_code == 412, stale.text
        assert stale.json()["current"]["held"] is True
        assert self._still_held(server, user_id)

    def test_the_hold_as_read_is_released(self, server):
        user_id, hold = self._held(server)
        released = server.post(
            f"/v1/privacy/legal-hold/{user_id}/release",
            json={"reason": "closed"},
            headers=self._root(server, f'"{hold["updated_at"]}"'),
        )
        assert released.status_code == 200, released.text
        assert not self._still_held(server, user_id)

    def test_without_if_match_a_release_applies(self, server):
        user_id, _ = self._held(server)
        released = server.post(
            f"/v1/privacy/legal-hold/{user_id}/release",
            json={"reason": "closed"},
            headers=self._root(server),
        )
        assert released.status_code == 200, released.text
        assert not self._still_held(server, user_id)
