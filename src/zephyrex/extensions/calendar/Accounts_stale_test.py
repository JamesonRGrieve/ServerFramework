# SPDX-License-Identifier: AGPL-3.0-or-later
"""Disconnecting a calendar names the account as read.

An account carries its version (``updated_at``). Disconnecting with a stale
If-Match is 412 with the account as it stands, and nothing is removed; with
the version read it goes. Disconnecting is an action (POST): without an
If-Match it applies as before, whatever IF_MATCH_REQUIRED says, as for the
other action routes."""

from typing import Any, Dict, Optional

import pytest

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.calendar import BLL_Calendar
from zephyrex.extensions.calendar.EXT_Calendar import EXT_Calendar
from zephyrex.testing.factories import create_user
from zephyrex.testing.QueryProbes import (
    ProbeContext,
    assert_probes_flat,
    iter_custom_routes,
)
from zephyrex.testing.WorldCopy import extension_tables

# A version no account has: the client read it long ago.
STALE = '"2000-01-01T00:00:00"'


def _headers(user: Any, if_match: Optional[str] = None) -> Dict[str, str]:
    headers = {"Authorization": f"Bearer {user.jwt}"}
    if if_match is not None:
        headers["If-Match"] = if_match
    return headers


class TestAStaleAccountIsNotDisconnected(ExtensionServerMixin):
    extension_class = EXT_Calendar

    @pytest.fixture(autouse=True)
    def no_calendar_service(self, monkeypatch) -> None:
        async def answer(*_: Any) -> Any:
            return []

        monkeypatch.setattr(BLL_Calendar, "on_account", answer)

    def _connected(self, server: Any) -> tuple[Any, Dict[str, Any]]:
        sam = create_user(server)
        made = server.post(
            "/v1/calendars/accounts",
            json={
                "provider": "caldav",
                "label": "Sam's",
                "calendar_url": "https://dav.example.org/cal/",
                "username": "someone",
                "password": "app-password",
            },
            headers=_headers(sam),
        )
        assert made.status_code == 200, made.text
        account: Dict[str, Any] = made.json()
        return sam, account

    def _accounts(self, server: Any, sam: Any) -> list[Dict[str, Any]]:
        return list(
            server.get("/v1/calendars/accounts", headers=_headers(sam)).json()[
                "accounts"
            ]
        )

    def _remove(self, server: Any, sam: Any, account: Dict[str, Any], if_match=None):
        return server.post(
            f"/v1/calendars/accounts/{account['id']}/remove",
            json={},
            headers=_headers(sam, if_match),
        )

    def test_an_account_shows_its_version(self, server):
        sam, account = self._connected(server)
        assert account["updated_at"]
        (listed,) = self._accounts(server, sam)
        assert listed["updated_at"] == account["updated_at"]

    def test_a_stale_view_disconnects_nothing(self, server):
        sam, account = self._connected(server)
        stale = self._remove(server, sam, account, STALE)
        assert stale.status_code == 412, stale.text
        assert stale.json()["current"]["id"] == account["id"]
        assert [a["id"] for a in self._accounts(server, sam)] == [account["id"]]

    def test_the_account_as_read_disconnects(self, server):
        sam, account = self._connected(server)
        left = self._remove(server, sam, account, f'"{account["updated_at"]}"')
        assert left.status_code == 200, left.text
        assert left.json()["accounts"] == []

    def test_without_if_match_it_disconnects_even_when_saves_require_one(
        self, server, monkeypatch
    ):
        monkeypatch.setenv("IF_MATCH_REQUIRED", "true")
        sam, account = self._connected(server)
        left = self._remove(server, sam, account)
        assert left.status_code == 200, left.text
        assert self._accounts(server, sam) == []


# Query probes (zephyrex.testing.QueryProbes), with the calendar service
# stubbed. Pending, as answers or reads of every account or share the
# requester has (the world's copies are the prober's own): accounts,
# disconnect, shares, share, unshare, shared_with_me, and free (busy time
# across all of each person's calendars). connect too: the copies are the
# prober's accounts, past the ten-account cap, so it answers 422.
def _probe_book(context: ProbeContext) -> Any:
    return context.server.post(
        "/v1/calendars/book",
        json={
            "title": "Probe",
            "start": "2027-01-04T10:00:00+00:00",
            "end": "2027-01-04T11:00:00+00:00",
        },
        headers=context.headers,
    )


QUERY_PROBES = {"CalendarManager.book_route": _probe_book}


class TestCalendarQueryProbes(ExtensionServerMixin):
    extension_class = EXT_Calendar

    @pytest.fixture(autouse=True)
    def no_calendar_service(self, monkeypatch) -> None:
        async def answer(*_: Any) -> Any:
            return []

        monkeypatch.setattr(BLL_Calendar, "on_account", answer)

    def test_query_probes_flat_with_unrelated_data(self, server: Any) -> None:
        """Booking into one's own calendar reads one account, however many
        the requester has."""
        prober = create_user(server)
        made = server.post(
            "/v1/calendars/accounts",
            json={
                "provider": "caldav",
                "label": "Probe",
                "calendar_url": "https://dav.example.org/cal/",
                "username": "someone",
                "password": "app-password",
            },
            headers=_headers(prober),
        )
        assert made.status_code == 200, made.text
        routes = [
            route
            for route in iter_custom_routes(server.app)
            if route.manager.__name__ == "CalendarManager"
        ]
        assert {route.key for route in routes} >= set(QUERY_PROBES)
        registry = server.app.state.model_registry
        assert_probes_flat(
            routes,
            QUERY_PROBES,
            ProbeContext(
                server=server,
                user=prober,
                team=None,
                entity=None,
                headers=_headers(prober),
            ),
            registry.database_manager.engine,
            extension_tables(registry.database_manager.Base.metadata, "calendar"),
        )
