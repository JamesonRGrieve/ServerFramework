# SPDX-License-Identifier: AGPL-3.0-or-later
"""POST /v1/user/reauthenticate: proving the password again inside the
current session (step-up) renews that same session with a fresh sign-in
time, never switches account, and is throttled like a login. A lockout
tripped from inside a session revokes that session."""

import time
import uuid
from typing import Any, Dict, Iterator, List

import jwt as pyjwt
import pytest

from zephyrex.lib.Environment import env
from zephyrex.lib.SessionCookies import CSRF_COOKIE, SESSION_COOKIE
from zephyrex.logic.BLL_Auth import UserManager, sign_in_methods
from zephyrex.testing.factories import TEST_PASSWORD, authorize_user, create_user

REAUTHENTICATE = "/v1/user/reauthenticate"
OTHER_PASSWORD = "otherpassword2"
TESTCLIENT = "testclient"


@pytest.fixture(autouse=True)
def fresh_address_lockout() -> Iterator[None]:
    """The address-keyed lockout is process-wide; every request here comes
    from the test client's one address."""
    UserManager._lockout_tracker.clear(TESTCLIENT, "password_login")
    yield
    UserManager._lockout_tracker.clear(TESTCLIENT, "password_login")


def _bearer(token: str) -> Dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _claims(token: str) -> Dict[str, Any]:
    claims: Dict[str, Any] = pyjwt.decode(token, options={"verify_signature": False})
    return claims


def _user(server: Any, password: str = TEST_PASSWORD) -> Any:
    return create_user(
        server, email=f"reauth_{uuid.uuid4().hex[:8]}@example.com", password=password
    )


def _session_keys(server: Any, user_id: str) -> List[str]:
    from zephyrex.extensions.auth_session.BLL_Session import SessionModel

    registry = server.app.state.model_registry
    SessionDB = SessionModel.DB(registry.DB.manager.Base)
    rows = SessionDB.list(
        requester_id=env("ROOT_ID"),
        model_registry=registry,
        filters=[SessionDB.user_id == user_id],
    )
    return sorted(str(row["session_key"]) for row in rows)


def _signed_in(server: Any, token: str) -> bool:
    status: int = server.get("/v1/user", headers=_bearer(token)).status_code
    assert status in (200, 401), status
    return status == 200


class TestReauthenticate:
    def test_the_right_password_renews_the_same_session(self, server: Any) -> None:
        user = _user(server)
        before = _claims(user.jwt)
        sessions = _session_keys(server, user.id)
        time.sleep(1.1)  # iat has one-second resolution

        renewed = server.post(
            REAUTHENTICATE, json={"password": TEST_PASSWORD}, headers=_bearer(user.jwt)
        )

        assert renewed.status_code == 200, renewed.text
        body = renewed.json()
        after = _claims(body["token"])
        assert after["jti"] == before["jti"] == body["session_key"]
        assert after["sub"] == user.id
        assert after["iat"] > before["iat"]
        # A reauthentication is a proof: the sign-in time step-up judges.
        assert after["auth_time"] == after["iat"]
        assert _session_keys(server, user.id) == sessions
        cookies = renewed.headers.get_list("set-cookie")
        assert any(c.startswith(f"{SESSION_COOKIE}={body['token']}") for c in cookies)
        assert any(c.startswith(f"{CSRF_COOKIE}=") for c in cookies)
        assert _signed_in(server, body["token"])

    def test_another_accounts_password_changes_nothing(self, server: Any) -> None:
        """Typing someone else's password (even naming them) is a wrong
        password: 401 that keeps the session, no account switch, no cookie
        touched, and it counts against the requester."""
        user, other = _user(server), _user(server, OTHER_PASSWORD)
        sessions = _session_keys(server, user.id)

        refused = server.post(
            REAUTHENTICATE,
            json={"password": OTHER_PASSWORD, "email": other.email},
            headers=_bearer(user.jwt),
        )

        assert refused.status_code == 401, refused.text
        assert refused.json()["detail"]["code"] == "reauthentication_failed"
        assert "insufficient_user_authentication" in (
            refused.headers["www-authenticate"]
        )
        assert refused.headers.get_list("set-cookie") == []
        assert "token" not in refused.text
        assert _session_keys(server, user.id) == sessions
        assert _signed_in(server, user.jwt)
        assert _failed_attempts(server, user.id) == 1
        assert _failed_attempts(server, other.id) == 0

    def test_a_browser_keeps_its_session_on_a_wrong_password(self, server: Any) -> None:
        user = _user(server)
        refused = server.post(
            REAUTHENTICATE,
            json={"password": "not-the-password-1"},
            headers={
                "Cookie": f"{SESSION_COOKIE}={user.jwt}; {CSRF_COOKIE}=csrf",
                "X-CSRF-Token": "csrf",
            },
        )
        assert refused.status_code == 401, refused.text
        assert refused.headers.get_list("set-cookie") == []

    def test_a_revoked_session_is_not_revived(self, server: Any) -> None:
        user = _user(server)
        assert server.post(
            "/v1/user/logout", headers=_bearer(user.jwt)
        ).status_code in (
            200,
            204,
        )
        refused = server.post(
            REAUTHENTICATE, json={"password": TEST_PASSWORD}, headers=_bearer(user.jwt)
        )
        assert refused.status_code == 401, refused.text
        assert not _signed_in(server, user.jwt)

    def test_the_lockout_revokes_the_session_it_was_tripped_from(
        self, server: Any
    ) -> None:
        """Wrong passwords from inside a live session are a stolen session's
        mark: the per-user lockout refuses and that session ends; the user's
        other sessions are untouched."""
        user = _user(server)
        other_session = authorize_user(server, user.email)
        statuses = []
        for _ in range(5):
            statuses.append(
                server.post(
                    REAUTHENTICATE,
                    json={"password": "not-the-password-1"},
                    headers=_bearer(user.jwt),
                ).status_code
            )
        assert statuses == [401, 401, 401, 401, 429], statuses
        assert not _signed_in(server, user.jwt)
        assert _signed_in(server, other_session)


class TestRenewSessionIsConditional:
    """The renewal is one conditional UPDATE: a revoke that wins the race
    stays revoked, and only the session's own user renews it."""

    def _renew(self, server: Any, session_key: str, user_id: str) -> bool:
        from zephyrex.extensions.auth_session.BLL_Session import renew_session

        renewed: bool = renew_session(
            session_key=session_key,
            user_id=user_id,
            model_registry=server.app.state.model_registry,
        )
        return renewed

    def test_a_live_session_of_its_user_is_renewed(self, server: Any) -> None:
        user = _user(server)
        assert self._renew(server, _claims(user.jwt)["jti"], user.id)

    def test_a_revoked_session_stays_revoked(self, server: Any) -> None:
        from zephyrex.extensions.auth_session.BLL_Session import revoke_session_key

        user = _user(server)
        session_key = _claims(user.jwt)["jti"]
        revoke_session_key(
            session_key=session_key, model_registry=server.app.state.model_registry
        )
        assert not self._renew(server, session_key, user.id)
        assert not _signed_in(server, user.jwt)

    def test_a_renewal_keeps_the_sessions_version(self, server: Any) -> None:
        """Reauthenticating is not an edit of the session: the If-Match the
        browser read before it still revokes the session (no false 412)."""
        from zephyrex.testing.factories import if_match_of

        user = _user(server)
        listed = server.get("/v1/session", headers=_bearer(user.jwt))
        assert listed.status_code == 200, listed.text
        held = listed.json()["sessions"][0]
        time.sleep(1.1)
        renewed = server.post(
            REAUTHENTICATE, json={"password": TEST_PASSWORD}, headers=_bearer(user.jwt)
        )
        assert renewed.status_code == 200, renewed.text

        revoked = server.delete(
            f"/v1/session/{held['id']}",
            headers={**_bearer(renewed.json()["token"]), **if_match_of(held)},
        )

        assert revoked.status_code == 204, revoked.text

    def test_another_users_session_is_not_renewed(self, server: Any) -> None:
        owner, other = _user(server), _user(server)
        assert not self._renew(server, _claims(owner.jwt)["jti"], other.id)


class TestSignInMethods:
    def test_a_password_user_without_extensions_has_only_a_password(
        self, server: Any
    ) -> None:
        user = _user(server)
        methods = sign_in_methods(user.id, server.app.state.model_registry)
        assert methods == {"password": True, "passkey": False, "oauth": [], "saml": []}

    def test_a_user_without_a_password_says_so(self, server: Any) -> None:
        """An account made by single sign-on has no password to prove."""
        from zephyrex.logic.BLL_Auth import UserModel

        registry = server.app.state.model_registry
        handle = f"sso_{uuid.uuid4().hex[:8]}"
        created = UserModel.DB(registry.DB.manager.Base).create(
            requester_id=env("SYSTEM_ID"),
            model_registry=registry,
            return_type="dto",
            override_dto=UserModel,
            email=f"{handle}@example.com",
            username=handle,
        )
        assert sign_in_methods(str(created.id), registry)["password"] is False

    def test_the_refusal_names_the_requesters_methods(self, server: Any) -> None:
        from fastapi import HTTPException

        from zephyrex.logic.BLL_Auth.recent_auth import step_up_refusal

        user = _user(server)
        methods = sign_in_methods(user.id, server.app.state.model_registry)
        refusal: HTTPException = step_up_refusal("do this", 900, methods)
        detail: Any = refusal.detail
        assert detail["sign_in_methods"] == methods


def _failed_attempts(server: Any, user_id: str) -> int:
    from zephyrex.extensions.auth_lockout.BLL_Lockout import FailedLoginAttemptModel

    registry = server.app.state.model_registry
    AttemptDB = FailedLoginAttemptModel.DB(registry.DB.manager.Base)
    return len(
        AttemptDB.list(
            requester_id=env("ROOT_ID"),
            model_registry=registry,
            filters=[AttemptDB.user_id == user_id],
        )
    )
