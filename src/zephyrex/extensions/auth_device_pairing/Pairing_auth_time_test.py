# SPDX-License-Identifier: AGPL-3.0-or-later
"""A paired device signs in by its approver's proof, not one of its own, so
its sign-in time is the approver's. Step-up and OIDC ``max_age`` judge that
time (the token's ``auth_time``): before it, the new device's token carried
only a fresh ``iat``, so a stale (or stolen) session could pair a device it
held and pass any step-up through it."""

import os
import time
import uuid
from typing import Any, Callable, Dict, Iterator

import jwt as pyjwt
import pytest
from fastapi.testclient import TestClient

from conftest import CORE_COMPANION_EXTENSIONS
from zephyrex.extensions.auth_mfa.BLL_Auth_MFA import (
    MultifactorMethodManager,
    MultifactorMethodType,
)
from zephyrex.lib.SessionCookies import SESSION_COOKIE
from zephyrex.testing.factories import create_user

pyotp = pytest.importorskip("pyotp")

_PAIRING = "/v1/auth/pairing"


@pytest.fixture(scope="module")
def server(request) -> Iterator[TestClient]:
    from zephyrex.pydantic2.sqlalchemy import prepare_test_registry
    from zephyrex.testing.apps import build_for

    prepare_test_registry()
    worker = os.environ.get("PYTEST_XDIST_WORKER", "main")
    app = build_for(
        request,
        db_prefix=f"test.pairing_auth_time.{worker}",
        extensions=",".join(
            [
                "auth_device_pairing",
                "auth_mfa",
                *[c for c in CORE_COMPANION_EXTENSIONS if c != "auth_mfa"],
            ]
        ),
    )
    # Session and binding cookies are Secure: only an https client keeps them.
    yield TestClient(app, base_url="https://testserver")


def _claims(token: str) -> Dict[str, Any]:
    claims: Dict[str, Any] = pyjwt.decode(token, options={"verify_signature": False})
    return claims


def _signed_in_at(token: str) -> int:
    claims = _claims(token)
    return int(claims.get("auth_time", claims["iat"]))


def _paired_token(server: TestClient, approver_token: str) -> str:
    """Pair a new device by ``approver_token``'s session; the device's
    session token."""
    device = TestClient(server.app, base_url="https://testserver")
    requested = device.post(
        f"{_PAIRING}/request", json={"requesting_device_type": "web"}
    )
    assert requested.status_code == 200, requested.text
    pairing = requested.json()
    approved = server.post(
        f"{_PAIRING}/approve",
        json={"token": pairing["qr_payload"].split("?token=", 1)[-1]},
        headers={"Authorization": f"Bearer {approver_token}"},
    )
    assert approved.status_code == 200, approved.text
    delivered = device.get(f"{_PAIRING}/{pairing['pairing_id']}/status")
    assert delivered.status_code == 200, delivered.text
    token: str = device.cookies[SESSION_COOKIE]
    return token


def test_a_paired_device_is_no_fresher_than_its_approver(server) -> None:
    user = create_user(server, email=f"pair_{uuid.uuid4().hex[:8]}@example.com")
    time.sleep(1.1)  # sign-in times have one-second resolution

    paired = _paired_token(server, user.jwt)

    assert _claims(paired)["jti"] != _claims(user.jwt)["jti"]
    assert _signed_in_at(paired) <= _signed_in_at(user.jwt)


def test_step_up_still_refuses_through_a_paired_device(
    server, set_env: Callable[[str, str], None]
) -> None:
    """A session whose sign-in is older than step-up allows pairs a device
    and tries the step-up action through it: still step_up_required."""
    user = create_user(server, email=f"pair_{uuid.uuid4().hex[:8]}@example.com")
    manager = MultifactorMethodManager(
        requester_id=user.id, model_registry=server.app.state.model_registry
    )
    method = manager.create(method_type=MultifactorMethodType.TOTP)
    totp = pyotp.TOTP(manager.totp_provisioning_route(method.id)["secret"])
    assert manager.verify_mfa_code(method.id, totp.now())
    set_env("STEP_UP_MAX_AGE_SECONDS", "2")
    time.sleep(3.1)  # the user's sign-in is now older than step-up allows

    paired = _paired_token(server, user.jwt)
    refused = server.post(
        f"/v1/user/mfa/{method.id}/disable",
        json={"code": totp.at(time.time() + totp.interval)},
        headers={"Authorization": f"Bearer {paired}"},
    )

    assert refused.status_code == 401, refused.text
    assert refused.json()["detail"]["code"] == "step_up_required"


def test_a_token_from_before_auth_time_is_not_recent(server) -> None:
    """A session token minted before the claim (a paired device's among
    them, with a fresh iat) carries no auth_time: step-up treats it as never
    signed in (fail closed), however new its iat."""
    from zephyrex.lib.Environment import env

    user = create_user(server, email=f"pair_{uuid.uuid4().hex[:8]}@example.com")
    manager = MultifactorMethodManager(
        requester_id=user.id, model_registry=server.app.state.model_registry
    )
    method = manager.create(method_type=MultifactorMethodType.TOTP)
    totp = pyotp.TOTP(manager.totp_provisioning_route(method.id)["secret"])
    assert manager.verify_mfa_code(method.id, totp.now())
    legacy = {k: v for k, v in _claims(user.jwt).items() if k != "auth_time"}
    legacy["iat"] = int(time.time())
    token = pyjwt.encode(legacy, env("JWT_SECRET"), algorithm=env("JWT_ALGORITHM"))
    me = server.get("/v1/user", headers={"Authorization": f"Bearer {token}"})
    assert me.status_code == 200, me.text  # a live session's token

    refused = server.post(
        f"/v1/user/mfa/{method.id}/disable",
        json={"code": totp.at(time.time() + totp.interval)},
        headers={"Authorization": f"Bearer {token}"},
    )

    assert refused.status_code == 401, refused.text
    assert refused.json()["detail"]["code"] == "step_up_required"
