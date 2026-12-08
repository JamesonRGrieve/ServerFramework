# SPDX-License-Identifier: AGPL-3.0-or-later
"""A change to an existing availability share names the share as read.

Sharing again with someone changes whether they may book: with a stale
If-Match that is 412 with the share as it stands, and so is stopping the
share; nothing is written. A new share names nothing, and without an
If-Match a change applies as before."""

from typing import Any, Dict, Optional

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.calendar.EXT_Calendar import EXT_Calendar
from zephyrex.lib.Environment import env
from zephyrex.testing.factories import add_user_to_team, create_team, create_user

# A version no share has: the client read it long ago.
STALE = '"2000-01-01T00:00:00"'


def _headers(user: Any, if_match: Optional[str] = None) -> Dict[str, str]:
    headers = {"Authorization": f"Bearer {user.jwt}"}
    if if_match is not None:
        headers["If-Match"] = if_match
    return headers


class TestAStaleShareWritesNothing(ExtensionServerMixin):
    extension_class = EXT_Calendar

    def _shared(self, server: Any) -> tuple[Any, Any, Dict[str, Any]]:
        """Alex shares availability with sam (no booking)."""
        alex, sam = create_user(server), create_user(server)
        team = create_team(server, alex.id, name=f"Friends of {alex.id[:8]}")
        add_user_to_team(server, sam.id, team.id, env("USER_ROLE_ID"))
        made = server.post(
            "/v1/calendars/shares",
            json={"viewer_user_id": sam.id},
            headers=_headers(alex, STALE),
        )
        # A new share names no version: an If-Match sent with it is ignored.
        assert made.status_code == 200, made.text
        (share,) = made.json()["shares"]
        return alex, sam, share

    def _shares(self, server: Any, alex: Any) -> list[Dict[str, Any]]:
        return list(
            server.get("/v1/calendars/shares", headers=_headers(alex)).json()["shares"]
        )

    def test_a_stale_booking_toggle_changes_nothing(self, server):
        alex, sam, _ = self._shared(server)
        stale = server.post(
            "/v1/calendars/shares",
            json={"viewer_user_id": sam.id, "can_book": True},
            headers=_headers(alex, STALE),
        )
        assert stale.status_code == 412, stale.text
        assert stale.json()["current"]["can_book"] is False
        assert [s["can_book"] for s in self._shares(server, alex)] == [False]

    def test_a_stale_view_stops_no_share(self, server):
        alex, sam, _ = self._shared(server)
        stale = server.post(
            f"/v1/calendars/shares/{sam.id}/remove",
            json={},
            headers=_headers(alex, STALE),
        )
        assert stale.status_code == 412, stale.text
        assert [s["user_id"] for s in self._shares(server, alex)] == [sam.id]

    def test_the_share_as_read_changes(self, server):
        alex, sam, share = self._shared(server)
        changed = server.post(
            "/v1/calendars/shares",
            json={"viewer_user_id": sam.id, "can_book": True},
            headers=_headers(alex, f'"{share["updated_at"]}"'),
        )
        assert changed.status_code == 200, changed.text
        (now,) = changed.json()["shares"]
        assert now["can_book"] is True and now["updated_at"] != share["updated_at"]
        stopped = server.post(
            f"/v1/calendars/shares/{sam.id}/remove",
            json={},
            headers=_headers(alex, f'"{now["updated_at"]}"'),
        )
        assert stopped.status_code == 200, stopped.text
        assert stopped.json()["shares"] == []

    def test_without_if_match_a_change_applies(self, server):
        alex, sam, _ = self._shared(server)
        changed = server.post(
            "/v1/calendars/shares",
            json={"viewer_user_id": sam.id, "can_book": True},
            headers=_headers(alex),
        )
        assert changed.status_code == 200, changed.text
