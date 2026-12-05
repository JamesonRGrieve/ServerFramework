# SPDX-License-Identifier: AGPL-3.0-or-later
"""The per-request context every layer below reads, as pure ASGI.

For each HTTP request this middleware:

- opens ``request_auth_scope()`` around the whole downstream app, so the
  token's session, checked here, is not checked again by the route's auth
  dependency, and the requester's row is read once for all the managers;
- verifies a bearer token (the session cookie's token arrives as one too)
  with ``verify_request_token``: the signature and claims on the loop, the
  session's revocation read in a worker thread, never on the loop; a valid
  token sets ``RequestContext.user``, an invalid one leaves it empty for
  the route's auth dependency to refuse;
- sets the request's deadline (``X-Request-Timeout-Ms``), its outbound
  ``traceparent`` and its correlation id;
- answers 504 when the deadline is exceeded before the response starts;
- adds ``Deprecation`` / ``Sunset`` from the matched route's manager.

It replaced a ``BaseHTTPMiddleware`` that ran the revocation read (a sync
database or Valkey lookup) on the event loop and ran every request in a
task of its own.
"""

import logging
import re
from typing import Any, List, Optional, Tuple

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from zephyrex.lib.RequestContext import (
    DeadlineExceededError,
    clear_request_context,
    mint_correlation_id,
    set_correlation_id,
    set_request_deadline_ms,
    set_request_user,
)

logger = logging.getLogger(__name__)

# Strict W3C trace-id: exactly 32 lowercase hex chars (the all-zero value is
# the W3C "invalid" sentinel and is rejected). The ingest path lowercases
# before matching so case-insensitive clients are still accepted (M-9).
STRICT_TRACE_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_INVALID_TRACE_ID = "0" * 32


def correlation_id_for(traceparent: Optional[str]) -> str:
    """The request's correlation id: the trace-id of a well-formed W3C
    ``traceparent`` (``<version>-<trace-id>-<parent-id>-<flags>``), so log
    lines correlate with tracing backends, or a fresh id."""
    if traceparent:
        parts = traceparent.split("-")
        if len(parts) >= 2:
            trace_id = parts[1].lower()
            if STRICT_TRACE_ID_RE.match(trace_id) and trace_id != _INVALID_TRACE_ID:
                return trace_id
    return mint_correlation_id()


def _header(scope: Scope, name: bytes) -> Optional[str]:
    for key, value in scope.get("headers") or ():
        if key.lower() == name:
            return str(value.decode("latin-1"))
    return None


def _bearer(scope: Scope) -> Optional[str]:
    authorization = _header(scope, b"authorization")
    if authorization and authorization.startswith("Bearer "):
        return authorization[len("Bearer ") :].strip() or None
    return None


def _lifecycle_headers(scope: Scope) -> List[Tuple[bytes, bytes]]:
    """``Deprecation`` / ``Sunset`` declared by the matched route's manager
    (``deprecated_in`` / ``sunset_in``), forwarded verbatim (Item 39)."""
    route = scope.get("route")
    endpoint = getattr(route, "endpoint", None) if route is not None else None
    manager_class = getattr(endpoint, "_router_mixin_manager", None)
    if manager_class is None:
        return []
    headers = []
    for name, attribute in (
        (b"deprecation", "deprecated_in"),
        (b"sunset", "sunset_in"),
    ):
        value = getattr(manager_class, attribute, None)
        if value:
            headers.append((name, str(value).encode("latin-1")))
    return headers


async def _authenticate(scope: Scope) -> None:
    token = _bearer(scope)
    if token is None:
        return
    from zephyrex.logic.RequestAuth import verify_request_token

    app = scope.get("app")
    model_registry = getattr(getattr(app, "state", None), "model_registry", None)
    try:
        payload = await verify_request_token(token, model_registry)
    except Exception:
        # A bad, expired or revoked token: no user; the route's auth
        # dependency produces the 401.
        return
    set_request_user(
        {
            "user_id": payload.get("sub"),
            "email": payload.get("email"),
            "timezone": payload.get("timezone", "UTC"),
        }
    )


class RequestContextMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        from zephyrex.logic.RequestAuth import request_auth_scope

        clear_request_context()
        traceparent_token: Any = None
        try:
            with request_auth_scope():
                await _authenticate(scope)

                timeout = _header(scope, b"x-request-timeout-ms")
                if timeout:
                    try:
                        set_request_deadline_ms(int(timeout))
                    except (TypeError, ValueError):
                        pass

                # Item 34: forward the inbound traceparent verbatim on every
                # outbound provider call; without one, no trace context.
                traceparent = _header(scope, b"traceparent")
                if traceparent:
                    try:
                        from zephyrex.lib.ProviderHTTPClient import set_traceparent

                        traceparent_token = set_traceparent(traceparent)
                    except ImportError:
                        traceparent_token = None
                set_correlation_id(correlation_id_for(traceparent))

                started = False

                async def send_with_lifecycle(message: Message) -> None:
                    nonlocal started
                    if message["type"] == "http.response.start":
                        started = True
                        extra = _lifecycle_headers(scope)
                        if extra:
                            message = {
                                **message,
                                "headers": [*message.get("headers", ()), *extra],
                            }
                    await send(message)

                try:
                    await self.app(scope, receive, send_with_lifecycle)
                except DeadlineExceededError as exc:
                    if started:
                        raise
                    logger.debug(
                        "Request deadline exceeded: %s (layer=%s)", exc, exc.layer
                    )
                    response = JSONResponse(
                        status_code=504,
                        content={"detail": "Request deadline exceeded"},
                    )
                    await response(scope, receive, send)
        finally:
            if traceparent_token is not None:
                try:
                    from zephyrex.lib.ProviderHTTPClient import _traceparent

                    _traceparent.reset(traceparent_token)
                except (ImportError, ValueError):
                    pass
            clear_request_context()
