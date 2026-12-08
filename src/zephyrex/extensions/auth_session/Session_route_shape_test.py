# SPDX-License-Identifier: AGPL-3.0-or-later
"""DELETE /v1/session/{id} answers exactly as it did as a custom_routes
entry (item 15 moved it to a typed @custom_route): 204 with no body for the
caller's own session, 403 for another user's, 404 for none (the
lookup's generic not-found answer)."""

import uuid
from typing import Any, Dict, List

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.auth_session.EXT_Session import AuthSessionExtension
from zephyrex.testing.factories import create_user, if_match_of


def _bearer(user: Any) -> Dict[str, str]:
    return {"Authorization": f"Bearer {user.jwt}"}


def _sessions(server: Any, user: Any) -> List[Dict[str, Any]]:
    listed = server.get("/v1/session", headers=_bearer(user))
    assert listed.status_code == 200, listed.text
    sessions: List[Dict[str, Any]] = listed.json().get("sessions", [])
    assert sessions, "a signed-in user holds a session"
    return sessions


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
