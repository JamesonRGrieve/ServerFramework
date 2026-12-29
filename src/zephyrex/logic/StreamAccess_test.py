# SPDX-License-Identifier: AGPL-3.0-or-later
"""A stream still open asks afresh whether its user is signed in: never from
what its own request verified, which lasts as long as the stream does."""

from typing import Any

import pytest
from starlette.requests import Request

from zephyrex.lib.Environment import env
from zephyrex.logic.BLL_Auth import UserManager, UserModel
from zephyrex.logic.RequestAuth import request_auth_scope, session_verified
from zephyrex.logic.RootAccess import root_update
from zephyrex.logic.StreamAccess import still_signed_in
from zephyrex.testing.factories import create_user
from zephyrex.testing.streams import open_request, revoke_token


async def test_a_signed_in_user_goes_on(server: Any, model_registry: Any) -> None:
    user, other = create_user(server), create_user(server)
    request = open_request(user.jwt)
    assert await still_signed_in(request, model_registry, user.id)
    assert not await still_signed_in(request, model_registry, other.id)
    assert await still_signed_in(request, model_registry, user.id, lambda: True)
    assert not await still_signed_in(request, model_registry, user.id, lambda: False)


async def test_a_session_revoked_during_the_request_is_seen(
    server: Any, model_registry: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = create_user(server)
    monkeypatch.setitem(
        _hooks(), "enforce_not_revoked", lambda payload, registry, db=None: None
    )
    with request_auth_scope():
        UserManager.auth(
            model_registry=model_registry, authorization=f"Bearer {user.jwt}"
        )
        # The request found the session good, and says so to its end.
        assert session_verified(UserManager._decode_jwt(user.jwt)["jti"])
        revoke_token(monkeypatch, user.jwt)
        assert not await still_signed_in(
            open_request(user.jwt), model_registry, user.id
        )


def _hooks() -> Any:
    from zephyrex.logic.BLL_Auth._shared import _session_hooks

    return _session_hooks


async def test_an_expired_or_foreign_token_ends_it(
    server: Any, model_registry: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    import jwt

    user = create_user(server)
    request = open_request(user.jwt)

    def expired(token: str) -> Any:
        raise jwt.ExpiredSignatureError("Signature has expired")

    assert not await still_signed_in(
        open_request("not.a.token"), model_registry, user.id
    )
    monkeypatch.setattr(UserManager, "_decode_jwt", staticmethod(expired))
    assert not await still_signed_in(request, model_registry, user.id)


async def test_a_disabled_account_ends_it(server: Any, model_registry: Any) -> None:
    user = create_user(server)
    root_update(UserModel, model_registry, user.id, active=False)
    assert not await still_signed_in(open_request(user.jwt), model_registry, user.id)
    assert not await still_signed_in(open_request(), model_registry, user.id)


async def test_the_operators_key_is_its_own_principal(
    server: Any, model_registry: Any
) -> None:
    keyed = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/stream",
            "query_string": b"",
            "headers": [(b"x-api-key", env("ROOT_API_KEY").encode())],
        }
    )
    assert await still_signed_in(keyed, model_registry, env("ROOT_ID"))
    assert not await still_signed_in(keyed, model_registry, env("SYSTEM_ID"))
