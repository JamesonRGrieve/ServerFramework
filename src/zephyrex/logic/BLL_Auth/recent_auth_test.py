# SPDX-License-Identifier: AGPL-3.0-or-later
"""Irreversible account actions need a sign-in within the step-up window:
a stale session, an API key or an unrecorded authentication gets a 401 the
client can act on; ROOT/SYSTEM and in-process code are not held to it."""

import time

import pytest
from fastapi import HTTPException

from zephyrex.lib import Environment
from zephyrex.lib.Environment import env
from zephyrex.logic.BLL_Auth.recent_auth import (
    STEP_UP_REQUIRED,
    recently_authenticated,
    require_recent_authentication,
)
from zephyrex.logic.RequestAuth import remember_authentication, request_auth_scope

USER = "00000000-0000-4000-8000-000000000123"
WINDOW = 900


@pytest.fixture(autouse=True)
def window(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Environment.settings, "STEP_UP_MAX_AGE_SECONDS", WINDOW)


def _refusal() -> HTTPException:
    with pytest.raises(HTTPException) as refused:
        require_recent_authentication(USER, "do the thing")
    return refused.value


def test_a_recent_sign_in_passes() -> None:
    with request_auth_scope():
        remember_authentication("session", time.time() - 60)
        require_recent_authentication(USER, "do the thing")


def test_a_stale_session_is_told_to_step_up() -> None:
    with request_auth_scope():
        remember_authentication("session", time.time() - WINDOW - 60)
        refused = _refusal()
    assert refused.status_code == 401
    assert isinstance(refused.detail, dict)
    assert refused.detail["code"] == STEP_UP_REQUIRED
    assert refused.detail["max_age_seconds"] == WINDOW
    assert refused.headers is not None
    challenge = refused.headers["WWW-Authenticate"]
    assert 'error="insufficient_user_authentication"' in challenge
    assert f"max_age={WINDOW}" in challenge


def test_an_api_key_never_steps_up() -> None:
    with request_auth_scope():
        remember_authentication("api_key", None)
        assert _refusal().status_code == 401


def test_an_unrecorded_authentication_inside_a_request_is_refused() -> None:
    with request_auth_scope():
        assert _refusal().status_code == 401


@pytest.mark.parametrize("requester", ["ROOT_ID", "SYSTEM_ID"])
def test_server_side_callers_are_not_held_to_it(requester: str) -> None:
    with request_auth_scope():
        remember_authentication("api_key", None)
        require_recent_authentication(env(requester), "do the thing")


def test_in_process_code_is_not_held_to_it() -> None:
    require_recent_authentication(USER, "do the thing")


def test_the_window_is_inclusive_and_measured_from_iat() -> None:
    now = 1_000_000.0
    with request_auth_scope():
        remember_authentication("session", now - WINDOW)
        assert recently_authenticated(WINDOW, now=now)
        assert not recently_authenticated(WINDOW, now=now + 1)


def test_a_token_without_auth_time_is_the_epoch() -> None:
    """Fail closed: a token minted before the claim never counts as recent,
    whatever its iat (pairing minted fresh ones without a proof)."""
    from zephyrex.logic.RequestAuth import token_authenticated_at

    now = int(time.time())
    assert token_authenticated_at({"iat": now}) == 0.0
    assert token_authenticated_at({"iat": now, "auth_time": now - 5}) == now - 5
    assert token_authenticated_at({"iat": now, "auth_time": "x"}) == 0.0
