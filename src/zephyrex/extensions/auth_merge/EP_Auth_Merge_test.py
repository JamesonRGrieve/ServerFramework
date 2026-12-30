# SPDX-License-Identifier: AGPL-3.0-or-later
"""Merging two accounts over REST: the target consents, the survivor merges,
and neither reads more as other merges pile up."""

from typing import Any, Dict

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.auth_merge.BLL_Auth_Merge import _mint_merge_consent_token
from zephyrex.extensions.auth_merge.EXT_Auth_Merge import EXT_Auth_Merge
from zephyrex.testing.factories import create_user
from zephyrex.testing.QueryProbes import (
    ProbeContext,
    assert_probes_flat,
    iter_custom_routes,
)
from zephyrex.testing.WorldCopy import extension_tables


def _headers(user: Any) -> Dict[str, str]:
    return {"Authorization": f"Bearer {user.jwt}"}


def _consent(server: Any, target: Any, survivor: Any) -> Any:
    return server.post(
        "/v1/auth/user-merge/consent",
        json={"initiating_user_id": survivor.id},
        headers=_headers(target),
    )


def _merge(server: Any, survivor: Any, target: Any, token: str) -> Any:
    return server.post(
        "/v1/auth/user-merge/merge",
        json={
            "initiating_user_id": survivor.id,
            "target_user_id": target.id,
            "consent_token": token,
        },
        headers=_headers(survivor),
    )


# Query probes (zephyrex.testing.QueryProbes). A merge uses its target up, so
# each call takes a new one.
def _probe_consent(context: ProbeContext) -> Any:
    return _consent(context.server, context.extra["target"], context.user)


def _probe_merge(context: ProbeContext) -> Any:
    target = context.extra["targets"].pop()
    # Minted here: the consent route's own limit is ten a minute.
    token = _mint_merge_consent_token(
        target_user_id=target.id, initiating_user_id=context.user.id
    )
    return _merge(context.server, context.user, target, token)


QUERY_PROBES = {
    "UserMergeManager.consent_route": _probe_consent,
    "UserMergeManager.merge_route": _probe_merge,
}


class TestMergeRoutes(ExtensionServerMixin):
    extension_class = EXT_Auth_Merge

    def test_a_consented_merge_disables_the_target(self, server: Any) -> None:
        survivor, target = create_user(server), create_user(server)
        consented = _consent(server, target, survivor)
        assert consented.status_code == 200, consented.text
        token = consented.json()["consent_token"]
        merged = _merge(server, survivor, target, token)
        assert merged.status_code == 200, merged.text
        assert merged.json()["merge_id"]
        refused = server.get("/v1/user", headers=_headers(target))
        assert refused.status_code == 403, refused.text
        assert refused.json()["detail"] == "User account is disabled"

    def test_query_probes_flat_with_unrelated_data(self, server: Any) -> None:
        """Consenting and merging take the same work however many merges
        there have been."""
        survivor, target = create_user(server), create_user(server)
        routes = [r for r in iter_custom_routes(server.app) if r.key in QUERY_PROBES]
        assert {route.key for route in routes} == set(QUERY_PROBES)
        database = server.app.state.model_registry.database_manager
        assert_probes_flat(
            routes,
            QUERY_PROBES,
            ProbeContext(
                server=server,
                user=survivor,
                team=None,
                entity=None,
                headers=_headers(survivor),
                # Two calls before the copies, two after.
                extra={
                    "target": target,
                    "targets": [create_user(server) for _ in range(4)],
                },
            ),
            database.engine,
            extension_tables(database.Base.metadata, "auth_merge"),
        )
