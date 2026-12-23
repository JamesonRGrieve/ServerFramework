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
from zephyrex.lib.InboundSecurity import reset_rate_limit_counts
from zephyrex.logic.BLL_Auth import UserManager
from zephyrex.testing.factories import create_user
from zephyrex.testing.QueryProbes import (
    ProbeContext,
    assert_probes_flat,
    iter_custom_routes,
)
from zephyrex.testing.WorldCopy import extension_tables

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


# Query probes (zephyrex.testing.QueryProbes): root holds a new user each
# call.
def _probe_place(context: ProbeContext) -> Any:
    reset_rate_limit_counts()  # sign-up allows 10 a minute from one address
    user = create_user(context.server)
    context.extra["held"] = user.id
    return context.server.post(
        f"/v1/privacy/legal-hold/{user.id}",
        json={"reason": "subpoena"},
        headers=context.headers,
    )


def _probe_held(context: ProbeContext) -> str:
    placed = _probe_place(context)
    assert placed.status_code == 200, placed.text
    held: str = context.extra["held"]
    return held


def _probe_read(context: ProbeContext) -> Any:
    return context.server.get(
        f"/v1/privacy/legal-hold/{_probe_held(context)}", headers=context.headers
    )


def _probe_release(context: ProbeContext) -> Any:
    return context.server.post(
        f"/v1/privacy/legal-hold/{_probe_held(context)}/release",
        json={"reason": "closed"},
        headers=context.headers,
    )


QUERY_PROBES = {
    "LegalHoldManager.place_route": _probe_place,
    "LegalHoldManager.read_route": _probe_read,
    "LegalHoldManager.release_route": _probe_release,
}


class TestLegalHoldQueryProbes(ExtensionServerMixin):
    extension_class = EXT_Privacy

    def test_query_probes_flat_with_unrelated_data(self, server):
        """Placing, reading and releasing read the one user's hold, however
        many other holds and privacy records there are."""
        routes = [
            route
            for route in iter_custom_routes(server.app)
            if route.manager.__name__ == "LegalHoldManager"
        ]
        assert {route.key for route in routes} >= set(QUERY_PROBES)
        registry = server.app.state.model_registry
        assert_probes_flat(
            routes,
            QUERY_PROBES,
            ProbeContext(
                server=server,
                user=None,
                team=None,
                entity=None,
                headers=TestAStaleReleaseKeepsTheHold._root(server),
            ),
            registry.database_manager.engine,
            extension_tables(registry.database_manager.Base.metadata, "privacy"),
        )
