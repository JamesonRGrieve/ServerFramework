# SPDX-License-Identifier: AGPL-3.0-or-later
"""What a request has already verified about its requester, for the rest of
that request only.

One authenticated request resolved its requester several times: the JWT
middleware and the route's auth dependency each checked the token's session
was not revoked, and each manager the route built read the requester's
``users`` row again. On ``GET /v1/team`` that was about six statements of
seven (SF Data's trace, 2026-12-04).

``request_auth_scope()`` opens a memo for one request (the JWT middleware
opens it first thing). Inside it:

- a session (the token's ``jti``) checked as not revoked is not checked again;
- the requester's row, once read for a manager, is reused by the others;
- how the requester authenticated (a session token and when it was
  issued, or an API key) is kept for ``require_recent_authentication``.

Nothing outlives the request: the memo is closed when the request ends, so a
task that runs on past it (``DetachedStreams``, a background job) verifies
again, and so does the next request: a revocation always takes effect on the
next request. Outside a request there is no memo and every check runs. A
user written or deleted through a manager is forgotten at once.
"""

from __future__ import annotations

import asyncio
import threading
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Dict, Iterator, Optional, Set, Tuple

# How a request authenticated: ("session", the token's iat in epoch
# seconds), ("api_key", None) for an issued key, or, for a key the deployment
# configured, (ROOT_KEY, None) or (SERVER_KEY, None). The kind only: never the
# credential.
Authentication = Tuple[str, Optional[float]]
ROOT_KEY = "root_key"
SERVER_KEY = "server_key"


class _Memo:
    """One request's verified sessions and requester rows; empty and closed
    once the request ends."""

    def __init__(self) -> None:
        self.open = True
        self.sessions: Set[str] = set()
        self.requesters: Dict[str, Any] = {}
        self.authentication: Optional[Authentication] = None
        # The request's threadpool calls share this memo.
        self.lock = threading.Lock()

    def close(self) -> None:
        with self.lock:
            self.open = False
            self.sessions.clear()
            self.requesters.clear()
            self.authentication = None


_memo: ContextVar[Optional[_Memo]] = ContextVar("zephyrex_request_auth", default=None)


def _live() -> Optional[_Memo]:
    memo = _memo.get()
    return memo if memo is not None and memo.open else None


@contextmanager
def request_auth_scope() -> Iterator[None]:
    """The memo for one request: opened here, closed (and emptied) when the
    block ends."""
    memo = _Memo()
    token = _memo.set(memo)
    try:
        yield
    finally:
        memo.close()
        _memo.reset(token)


def session_verified(session_key: str) -> bool:
    """Whether this request has already found ``session_key`` not revoked."""
    memo = _live()
    if memo is None:
        return False
    with memo.lock:
        return memo.open and session_key in memo.sessions


def remember_session(session_key: str) -> None:
    """Record that ``session_key`` was checked and is not revoked."""
    memo = _live()
    if memo is not None:
        with memo.lock:
            if memo.open:
                memo.sessions.add(session_key)


def forget_session(session_key: Optional[str] = None) -> None:
    """Check ``session_key`` (every session when None) again on its next use
    in this request: it was just revoked."""
    memo = _live()
    if memo is not None:
        with memo.lock:
            if session_key is None:
                memo.sessions.clear()
            else:
                memo.sessions.discard(session_key)


def remember_authentication(method: str, issued_at: Optional[float]) -> None:
    """Record how this request's requester authenticated: ``"session"``
    with the token's ``iat`` (when the credential was last proven: each
    sign-in mints a new token), or ``"api_key"``."""
    memo = _live()
    if memo is not None:
        with memo.lock:
            if memo.open:
                memo.authentication = (method, issued_at)


def in_request() -> bool:
    """Whether this code runs for a client's request (inside
    :func:`request_auth_scope`), not in-process."""
    return _live() is not None


def request_authentication() -> Optional[Authentication]:
    """How this request's requester authenticated, if it was recorded."""
    memo = _live()
    if memo is None:
        return None
    with memo.lock:
        return memo.authentication if memo.open else None


def acts_as_root_itself(requester_id: Optional[str]) -> bool:
    """Whether ``requester_id`` is ROOT, and is the one really asking: the
    request presented the configured ``ROOT_API_KEY``, or this is server code
    outside any request.

    ROOT never has a session, so nothing else a request can carry is ROOT.
    For what the operator alone may do, where naming ROOT is not enough: code
    serving another person's request may pass ROOT's id, and so may a task
    that request started and that runs on after it (its memo is closed, not
    absent), which is refused too."""
    from zephyrex.database.StaticPermissions import is_root_id

    if requester_id is None or not is_root_id(str(requester_id)):
        return False
    return _memo.get() is None or request_authentication() == (ROOT_KEY, None)


def remembered_requester(user_id: str) -> Any:
    """The requester row this request already read for ``user_id``, or None."""
    memo = _live()
    if memo is None:
        return None
    with memo.lock:
        return memo.requesters.get(user_id) if memo.open else None


def remember_requester(user_id: str, row: Any) -> None:
    """Keep the requester row read for ``user_id`` for this request's other
    managers."""
    memo = _live()
    if memo is not None:
        with memo.lock:
            if memo.open:
                memo.requesters[user_id] = row


def forget_requester(user_id: str) -> None:
    """Read ``user_id``'s row again on its next use: it was just written."""
    memo = _live()
    if memo is not None:
        with memo.lock:
            memo.requesters.pop(user_id, None)


async def verify_request_token(token: str, model_registry: Any) -> Dict[str, Any]:
    """A bearer token's verified claims, for async code on the event loop
    (the JWT middleware): the signature and claims are checked here, and the
    session's revocation check (a database or Valkey read) runs in a worker
    thread. Inside :func:`request_auth_scope` the session is then
    remembered, so the route's auth dependency does not check it again.

    Raises as ``UserManager.verify_token`` does for a bad, expired or
    revoked token (``jwt.InvalidTokenError`` or a 401 ``HTTPException``)."""
    from zephyrex.logic.BLL_Auth import UserManager

    payload = UserManager._decode_jwt(token)
    remember_authentication("session", token_authenticated_at(payload))
    if model_registry is not None:
        # asyncio.to_thread copies this context: the worker sees the
        # request's memo, so what it verifies is remembered for the request.
        await asyncio.to_thread(
            UserManager._enforce_session_not_revoked, payload, model_registry
        )
    return payload


# The claim a session token carries for when its user last proved who they
# are. ``iat`` is when the token was minted; they differ when a token is
# minted without a proof (a paired device inherits its approver's).
AUTH_TIME_CLAIM = "auth_time"


def token_authenticated_at(payload: Dict[str, Any]) -> float:
    """When a verified token's user last authenticated, in epoch seconds: its
    ``auth_time``. What step-up and OIDC ``max_age`` judge.

    A token without one (minted before the claim) is the epoch, never its
    ``iat``: device pairing minted a fresh ``iat`` with no proof, so falling
    back to it would keep that bypass until such tokens expire. Failing
    closed costs a session from before the claim one step-up prompt."""
    value = payload.get(AUTH_TIME_CLAIM)
    if isinstance(value, bool):
        return 0.0
    try:
        return float(value) if value is not None else 0.0
    except (TypeError, ValueError):
        return 0.0
