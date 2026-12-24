# SPDX-License-Identifier: AGPL-3.0-or-later
"""DELETE /v1/session/{id} answers exactly as it did as a custom_routes
entry (item 15 moved it to a typed @custom_route): 204 with no body for the
caller's own session, 403 for another user's, 404 for none (the
lookup's generic not-found answer)."""

import uuid
from typing import Any, Dict, List

import jwt as pyjwt

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.auth_session.BLL_Session import SessionModel
from zephyrex.extensions.auth_session.EXT_Session import AuthSessionExtension
from zephyrex.lib.Environment import env
from zephyrex.lib.InboundSecurity import reset_rate_limit_counts
from zephyrex.testing.factories import authorize_user, create_user, if_match_of
from zephyrex.testing.QueryProbes import (
    ProbeContext,
    assert_probes_flat,
    iter_custom_routes,
)
from zephyrex.testing.WorldCopy import extension_tables


def _bearer(user: Any) -> Dict[str, str]:
    return {"Authorization": f"Bearer {user.jwt}"}


def _sessions(server: Any, user: Any) -> List[Dict[str, Any]]:
    listed = server.get("/v1/session", headers=_bearer(user))
    assert listed.status_code == 200, listed.text
    sessions: List[Dict[str, Any]] = listed.json().get("sessions", [])
    assert sessions, "a signed-in user holds a session"
    return sessions


# Query probes (zephyrex.testing.QueryProbes).
def _probe_revoke(context: ProbeContext) -> Any:
    """Sign in again (a fresh session each call), find that session by its
    key as the sign-in pipeline does, and revoke it as a correct client
    does (naming its version)."""
    reset_rate_limit_counts()
    token = authorize_user(context.server, context.user.email)
    key = pyjwt.decode(token, options={"verify_signature": False})["jti"]
    registry = context.server.app.state.model_registry
    session = SessionModel.DB(registry.DB.manager.Base).get(
        requester_id=env("ROOT_ID"),
        model_registry=registry,
        session_key=key,
        return_type="dto",
        override_dto=SessionModel,
    )
    assert session is not None, "the sign-in made a session"
    return context.server.delete(
        f"/v1/session/{session.id}",
        headers={**context.headers, **if_match_of(session)},
    )


QUERY_PROBES = {"SessionManager.revoke_session_route": _probe_revoke}


class TestRevokeSessionShape(ExtensionServerMixin):
    extension_class = AuthSessionExtension

    def _user(self, server: Any) -> Any:
        return create_user(server, email=f"sess_{uuid.uuid4().hex[:8]}@example.com")

    def test_revoking_ones_own_session_is_a_bare_204(self, server: Any) -> None:
        user = self._user(server)
        session = _sessions(server, user)[0]
        revoked = server.delete(
            f"/v1/session/{session['id']}",
            headers={**_bearer(user), **if_match_of(session)},
        )
        assert revoked.status_code == 204, revoked.text
        assert revoked.content == b""

    def test_query_probes_flat_with_unrelated_data(self, server: Any) -> None:
        """Revoking a session reads that session, however many sessions
        other users hold."""
        user = self._user(server)
        routes = [r for r in iter_custom_routes(server.app) if r.key in QUERY_PROBES]
        assert {route.key for route in routes} == set(QUERY_PROBES)
        registry = server.app.state.model_registry
        metadata = registry.database_manager.Base.metadata
        assert_probes_flat(
            routes,
            QUERY_PROBES,
            ProbeContext(
                server=server, user=user, team=None, entity=None, headers=_bearer(user)
            ),
            registry.database_manager.engine,
            extension_tables(metadata, "auth_session"),
        )

    def test_another_users_session_is_refused(self, server: Any) -> None:
        owner, other = self._user(server), self._user(server)
        session = _sessions(server, owner)[0]
        refused = server.delete(
            f"/v1/session/{session['id']}",
            headers={**_bearer(other), **if_match_of(session)},
        )
        assert refused.status_code == 403, refused.text
        assert refused.json() == {"detail": "Cannot revoke another user's session"}

    def test_no_such_session_is_a_404(self, server: Any) -> None:
        user = self._user(server)
        missing = server.delete(f"/v1/session/{uuid.uuid4()}", headers=_bearer(user))
        assert missing.status_code == 404, missing.text
        # The lookup's own not-found answer (it raises before the route's
        # "Session not found" check), as the legacy route gave it.
        assert missing.json() == {
            "detail": "Request searched SessionModel and could not find the "
            "required record."
        }
