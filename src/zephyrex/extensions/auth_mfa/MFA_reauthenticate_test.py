# SPDX-License-Identifier: AGPL-3.0-or-later
"""Reauthenticating a user with a second factor: the password yields a
challenge bound to the session it came from (``sid``) and to the user
(``sub``); answering it renews that same session and never makes one. A
code of another user's does not answer it."""

import time
import uuid
from typing import Any, Dict, Iterator, List, Tuple

import jwt as pyjwt
import pytest

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.auth_mfa.BLL_Auth_MFA import (
    MultifactorMethodManager,
    MultifactorMethodType,
)
from zephyrex.extensions.auth_mfa.EXT_Auth_MFA import EXT_Auth_MFA
from zephyrex.lib.Environment import env
from zephyrex.logic.BLL_Auth import UserManager
from zephyrex.testing.factories import TEST_PASSWORD, create_user

pyotp = pytest.importorskip("pyotp")

REAUTHENTICATE = "/v1/user/reauthenticate"
AUTHORIZE_MFA = "/v1/user/authorize/mfa"


@pytest.fixture(autouse=True)
def fresh_address_lockout() -> Iterator[None]:
    UserManager._lockout_tracker.clear("testclient", "password_login")
    yield
    UserManager._lockout_tracker.clear("testclient", "password_login")


def _bearer(token: str) -> Dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _claims(token: str) -> Dict[str, Any]:
    claims: Dict[str, Any] = pyjwt.decode(token, options={"verify_signature": False})
    return claims


def _enrolled_user(server: Any) -> Tuple[Any, Any, str]:
    """A signed-in user (their token predates the factor) with a verified
    TOTP method; the enrolment code is spent."""
    user = create_user(
        server,
        email=f"mfa_re_{uuid.uuid4().hex[:8]}@example.com",
        password=TEST_PASSWORD,
    )
    manager = MultifactorMethodManager(
        requester_id=user.id, model_registry=server.app.state.model_registry
    )
    method = manager.create(method_type=MultifactorMethodType.TOTP)
    totp = pyotp.TOTP(manager.totp_provisioning_route(method.id)["secret"])
    assert manager.verify_mfa_code(method.id, totp.now())
    return user, totp, str(method.id)


def _next_code(totp: Any) -> str:
    code: str = totp.at(time.time() + totp.interval)
    return code


def _session_keys(server: Any, user_id: str) -> List[str]:
    from zephyrex.extensions.auth_session.BLL_Session import SessionModel

    registry = server.app.state.model_registry
    SessionDB = SessionModel.DB(registry.DB.manager.Base)
    return sorted(
        str(row["session_key"])
        for row in SessionDB.list(
            requester_id=env("ROOT_ID"),
            model_registry=registry,
            filters=[SessionDB.user_id == user_id],
        )
    )


def _challenge(server: Any, user: Any) -> Dict[str, Any]:
    answered = server.post(
        REAUTHENTICATE, json={"password": TEST_PASSWORD}, headers=_bearer(user.jwt)
    )
    assert answered.status_code == 200, answered.text
    body: Dict[str, Any] = answered.json()
    assert body["mfa_required"] is True
    assert "token" not in body
    return body


class TestReauthenticateWithASecondFactor(ExtensionServerMixin):
    extension_class = EXT_Auth_MFA

    def test_the_challenge_renews_the_same_session(self, server: Any) -> None:
        user, totp, _ = _enrolled_user(server)
        before = _claims(user.jwt)
        sessions = _session_keys(server, user.id)
        challenge = _challenge(server, user)["challenge_token"]
        claims = _claims(challenge)
        assert claims["sid"] == before["jti"] and claims["sub"] == user.id
        time.sleep(1.1)  # iat has one-second resolution

        done = server.post(
            AUTHORIZE_MFA,
            json={"challenge_token": challenge, "code": _next_code(totp)},
        )

        assert done.status_code == 200, done.text
        after = _claims(done.json()["token"])
        assert after["jti"] == before["jti"]
        assert after["iat"] > before["iat"]
        assert _session_keys(server, user.id) == sessions

    def test_another_users_code_does_not_answer_it(self, server: Any) -> None:
        user, _, _ = _enrolled_user(server)
        _, other_totp, _ = _enrolled_user(server)
        sessions = _session_keys(server, user.id)
        challenge = _challenge(server, user)["challenge_token"]

        refused = server.post(
            AUTHORIZE_MFA,
            json={"challenge_token": challenge, "code": _next_code(other_totp)},
        )

        assert refused.status_code == 401, refused.text
        assert _session_keys(server, user.id) == sessions
        me = server.get("/v1/user", headers=_bearer(user.jwt))
        assert me.status_code == 200, me.text

    def test_step_up_names_the_users_ways_to_reauthenticate(
        self, server: Any, set_env: Any
    ) -> None:
        user, totp, method_id = _enrolled_user(server)
        set_env("STEP_UP_MAX_AGE_SECONDS", "-1")
        refused = server.post(
            f"/v1/user/mfa/{method_id}/disable",
            json={"code": _next_code(totp)},
            headers=_bearer(user.jwt),
        )
        assert refused.status_code == 401, refused.text
        detail = refused.json()["detail"]
        assert detail["code"] == "step_up_required"
        assert detail["sign_in_methods"] == {
            "password": True,
            "passkey": False,
            "oauth": [],
            "saml": [],
        }
