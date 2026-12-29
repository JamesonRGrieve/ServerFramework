# SPDX-License-Identifier: AGPL-3.0-or-later
"""A new account starts with an authenticator-app method to finish setting up
(SFO #121), and the registration answer carries what the app needs."""

import base64
import uuid
from typing import Any, Dict, List

import pyotp

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.auth_mfa import BLL_Auth_MFA
from zephyrex.extensions.auth_mfa.BLL_Auth_MFA import MultifactorMethodManager
from zephyrex.extensions.auth_mfa.EXT_Auth_MFA import EXT_Auth_MFA
from zephyrex.logic.BLL_Auth import UserManager
from zephyrex.testing.factories import TEST_PASSWORD


class TestSignUp(ExtensionServerMixin):
    extension_class = EXT_Auth_MFA

    def _register(self, server: Any) -> Dict[str, Any]:
        response = server.post(
            "/v1/user",
            json={
                "user": {
                    "email": f"mfa_new_{uuid.uuid4().hex[:8]}@example.com",
                    "password": TEST_PASSWORD,
                }
            },
        )
        assert response.status_code == 201, response.text
        body: Dict[str, Any] = response.json()
        return body

    def _login(self, server: Any, email: str) -> Dict[str, Any]:
        basic = base64.b64encode(f"{email}:{TEST_PASSWORD}".encode()).decode()
        response = server.post(
            "/v1/user/authorize", headers={"Authorization": f"Basic {basic}"}
        )
        assert response.status_code == 200, response.text
        server.cookies.clear()
        body: Dict[str, Any] = response.json()
        return body

    def _methods(self, server: Any, user_id: str) -> List[Any]:
        return MultifactorMethodManager(
            requester_id=user_id, model_registry=server.app.state.model_registry
        ).list(user_id=user_id)

    def test_the_answer_sets_up_the_app_and_login_asks_only_once_proven(self, server):
        account = self._register(server)
        setup = account["mfa"]
        assert setup["method_type"] == "totp"
        assert setup["provisioning_uri"].startswith("otpauth://totp/")
        assert setup["secret"] in setup["provisioning_uri"]
        (method,) = self._methods(server, account["id"])
        assert method.id == setup["method_id"] and method.verification is False

        login = self._login(server, account["email"])
        assert "mfa_required" not in login

        verified = server.post(
            f"/v1/user/mfa/{setup['method_id']}/verify",
            json={"code": pyotp.TOTP(setup["secret"]).now()},
            headers={"Authorization": f"Bearer {login['token']}"},
        )
        assert verified.json() == {"verified": True}, verified.text
        assert self._login(server, account["email"])["mfa_required"] is True

    def test_an_account_made_by_single_sign_on_gets_one_too(self, server):
        user = UserManager.store_external(
            server.app.state.model_registry,
            email=f"mfa_sso_{uuid.uuid4().hex[:8]}@example.com",
        )
        (method,) = self._methods(server, user.id)
        assert method.method_type == "totp" and method.verification is False

    def test_a_method_that_cannot_be_made_does_not_cost_the_account(
        self, server, monkeypatch
    ):
        def fail(self: Any, **kwargs: Any) -> None:
            raise RuntimeError("no encryption key")

        monkeypatch.setattr(
            BLL_Auth_MFA.MultifactorMethodManager, "generate_totp_secret", fail
        )
        account = self._register(server)
        assert account["id"] and "mfa" not in account
        assert self._methods(server, account["id"]) == []
