# SPDX-License-Identifier: AGPL-3.0-or-later
"""Whether a live stream may go on, asked again while it is open.

A stream outlives the check that opened it. Its manager keeps the requester
it was built for, so on its own a stream runs on after a sign-out, a revoked
session, an expired token or a disabled account. Each stream asks this once
a minute, and ends when the answer is no::

    if not await still_signed_in(request, self.model_registry, user_id):
        return

A stream that ends this way says nothing about the record it followed: the
client reconnects with a fresh token, or is answered 401.
"""

from __future__ import annotations

from typing import Any, Callable, Optional

from fastapi import HTTPException, Request

from zephyrex.lib.OffLoop import call_off_loop


async def still_signed_in(
    request: Request,
    model_registry: Any,
    user_id: str,
    and_may: Optional[Callable[[], bool]] = None,
) -> bool:
    """Whether the credentials ``request`` came with still sign in
    ``user_id``, and ``and_may()`` (if given) allows it: read now, on a
    worker thread, never from what the request has already verified."""
    allowed: bool = await call_off_loop(
        _ask, request, model_registry, str(user_id), and_may
    )
    return allowed


def _ask(
    request: Request,
    model_registry: Any,
    user_id: str,
    and_may: Optional[Callable[[], bool]],
) -> bool:
    from zephyrex.database.RequestSessions import detach_request_sessions
    from zephyrex.logic.RequestAuth import request_auth_scope

    # This thread's own copy of the context. The request's scopes last as
    # long as the stream: its memo would answer for a session revoked since,
    # and its list of sessions would grow with every check.
    detach_request_sessions()
    with request_auth_scope():
        if not _signs_in(request, model_registry, user_id):
            return False
        return and_may is None or and_may()


def _signs_in(request: Request, model_registry: Any, user_id: str) -> bool:
    from zephyrex.lib.AuthProvider import get_auth_provider
    from zephyrex.lib.InboundSecurity import resolve_principal_from_api_key
    from zephyrex.logic.UserVisibility import active_user

    api_key = request.headers.get("x-api-key")
    authorization = request.headers.get("authorization")
    if not api_key and not authorization:
        # Opened in process, not over HTTP, where a signed-in route refuses a
        # request without credentials: the account is all there is to ask.
        return active_user(model_registry, user_id)
    principal = resolve_principal_from_api_key(api_key) if api_key else None
    if principal:
        return str(principal) == user_id
    try:
        user = get_auth_provider().auth(
            model_registry=model_registry,
            authorization=authorization or f"Bearer {api_key}",
            request=request,
        )
    except HTTPException as refused:
        if refused.status_code in (401, 403):
            return False
        raise
    return user is not None and str(user.id) == user_id
