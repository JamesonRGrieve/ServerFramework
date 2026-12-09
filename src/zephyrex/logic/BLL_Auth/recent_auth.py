# SPDX-License-Identifier: AGPL-3.0-or-later
"""Irreversible account actions need a recent sign-in (step-up).

A session lasts for weeks, so a stolen session token (or a device left
signed in) could otherwise consent to the account being merged away, mint
an API key that outlives the session, or switch off a second factor. These
actions now require that the requester proved a credential within
``STEP_UP_MAX_AGE_SECONDS`` (15 minutes by default): the session token's
``iat``, which each sign-in mints afresh.

Refused, the client gets a 401 it can act on: ``detail.code`` is
``step_up_required``, ``detail.max_age_seconds`` the window, and the
``WWW-Authenticate`` header carries ``error="insufficient_user_authentication"``
and ``max_age`` (RFC 9470). The client signs the user in again (password,
then their second factor if they have one) and retries with the new token.

- An API key never satisfies it: a key cannot step up, and a key that may
  mint keys or disarm a factor would outlive the session it came from.
- ROOT and SYSTEM (server-side callers) are not held to it.
- Code running in-process, outside any client request, is not held to it:
  there is no session to be stale.
"""

import time
from typing import Any, Dict, Optional

from fastapi import HTTPException

from zephyrex.lib.Environment import env
from zephyrex.lib.SessionCookies import INSUFFICIENT_USER_AUTHENTICATION
from zephyrex.logic.AbstractLogicManager.ownership import server_side
from zephyrex.logic.RequestAuth import in_request, request_authentication

STEP_UP_REQUIRED = "step_up_required"


# How a route that may refuse with ``step_up_refusal`` documents it in
# OpenAPI (``@custom_route(step_up=True)``).
STEP_UP_RESPONSE: Dict[str, Any] = {
    "description": (
        "Unauthorized: missing or invalid authentication, or (detail.code "
        "`step_up_required`) this action needs a more recent sign-in: sign "
        "the user in again (detail.sign_in_methods names their ways) and "
        "retry with the new token. An API key never satisfies it"
    ),
    "headers": {
        "WWW-Authenticate": {
            "description": (
                f'Bearer error="{INSUFFICIENT_USER_AUTHENTICATION}", '
                'error_description="...", max_age=<seconds> (RFC 9470)'
            ),
            "schema": {"type": "string"},
        }
    },
    "content": {
        "application/json": {
            "schema": {
                "type": "object",
                "properties": {
                    "detail": {
                        "type": "object",
                        "properties": {
                            "code": {"type": "string", "const": STEP_UP_REQUIRED},
                            "message": {"type": "string"},
                            "max_age_seconds": {"type": "integer"},
                            "sign_in_methods": {"type": "object"},
                        },
                        "required": ["code", "message", "max_age_seconds"],
                    }
                },
            }
        }
    },
}


def step_up_max_age_seconds() -> int:
    return int(env("STEP_UP_MAX_AGE_SECONDS"))


def recently_authenticated(max_age_seconds: int, now: Optional[float] = None) -> bool:
    """Whether this request's requester signed in within ``max_age_seconds``."""
    authentication = request_authentication()
    if authentication is None:
        return False
    method, issued_at = authentication
    if method != "session" or issued_at is None:
        return False
    age = (time.time() if now is None else now) - issued_at
    return age <= max_age_seconds


def require_recent_authentication(
    requester_id: Optional[str], action: str, model_registry: Any = None
) -> None:
    """401 ``step_up_required`` unless the requester signed in recently
    enough to ``action`` (see the module doc). With ``model_registry`` the
    refusal names the requester's own ways to sign in again."""
    if server_side(requester_id) or not in_request():
        return
    max_age = step_up_max_age_seconds()
    if recently_authenticated(max_age):
        return
    methods = None
    if model_registry is not None and requester_id is not None:
        from zephyrex.logic.BLL_Auth._shared import sign_in_methods

        methods = sign_in_methods(str(requester_id), model_registry)
    raise step_up_refusal(action, max_age, methods)


def step_up_refusal(
    action: str, max_age: int, methods: Optional[Dict[str, Any]] = None
) -> HTTPException:
    """The 401 ``step_up_required`` refusal; ``methods`` (the requester's
    ``sign_in_methods``) under ``sign_in_methods``. Its WWW-Authenticate error
    keeps a browser's session cookies (lib.SessionCookies): the session is
    good, only this action wants a fresher sign-in."""
    detail: Dict[str, Any] = {
        "code": STEP_UP_REQUIRED,
        "message": (
            f"To {action}, sign in again: it needs a sign-in within the "
            f"last {max_age // 60 or 1} minutes"
            if max_age > 0
            else f"To {action}, sign in again"
        ),
        "max_age_seconds": max_age,
    }
    if methods is not None:
        detail["sign_in_methods"] = methods
    return HTTPException(
        status_code=401,
        detail=detail,
        headers={
            "WWW-Authenticate": (
                f'Bearer error="{INSUFFICIENT_USER_AUTHENTICATION}", '
                'error_description="A more recent sign-in is required", '
                f"max_age={max_age}"
            )
        },
    )
