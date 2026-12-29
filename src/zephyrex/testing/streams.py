# SPDX-License-Identifier: AGPL-3.0-or-later
"""Testing a live stream's end: a request that stays open, signed in with a
token, and that token's session revoked."""

import asyncio
from typing import Any, Dict, Optional

import pytest
from fastapi import HTTPException
from starlette.requests import Request


def open_request(token: Optional[str] = None) -> Request:
    """A GET whose client stays connected (the test closes the stream), with
    ``token`` as its bearer token."""

    async def receive() -> Dict[str, Any]:
        await asyncio.Event().wait()
        return {"type": "http.disconnect"}

    headers = [(b"authorization", f"Bearer {token}".encode())] if token else []
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/stream",
            "query_string": b"",
            "headers": headers,
        },
        receive=receive,
    )


def revoke_token(monkeypatch: pytest.MonkeyPatch, token: str) -> None:
    """Revoke the session ``token`` belongs to, as ``auth_session`` does,
    whether or not the app under test loaded it."""
    from zephyrex.logic.BLL_Auth import UserManager
    from zephyrex.logic.BLL_Auth._shared import _session_hooks
    from zephyrex.logic.SessionRevocation import mark_session_revoked, session_revoked

    def enforce(payload: Dict[str, Any], model_registry: Any, db: Any = None) -> None:
        if session_revoked(payload["jti"]):
            raise HTTPException(status_code=401, detail="Session has been revoked")

    monkeypatch.setitem(_session_hooks, "enforce_not_revoked", enforce)
    mark_session_revoked(UserManager._decode_jwt(token)["jti"])
