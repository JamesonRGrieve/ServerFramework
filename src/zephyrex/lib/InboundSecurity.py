# SPDX-License-Identifier: AGPL-3.0-or-later
"""
Inbound surface security primitives.

Item 71 — CORS validation, inbound rate-limiting decorator, and brute-force
lockout policy.

This module is the inbound counterpart to outbound security primitives:
- CORS configuration validators that fail fast in production with insecure
  combinations (`*` origin + `allow_credentials=True`, or `*` in production).
- A `@rate_limit("100/min", scope="ip")` decorator that annotates callable
  endpoints with rate-limit metadata. Enforcement consumes Item 69's
  `DistributedCounter` when available; falls back to a per-process in-memory
  counter when not.
- A `LockoutPolicy` dataclass and an in-memory `LockoutTracker` per
  `(actor_key, flow)` for brute-force protection on auth flows.
- A pluggable `AnomalyDetector` ABC (default `NoOpAnomalyDetector`) so each
  auth flow can hand off failure events without inventing a captcha or SIEM
  integration on the spot.

Multi-worker deployments share lockout state through `set_lockout_backend`
(the database_memory extension wires Valkey's) — see `LockoutTracker`.
"""

from __future__ import annotations

import functools
import ipaddress
import json
import os
import re
import time
import weakref
from abc import ABC, abstractmethod
from collections import defaultdict, deque
from collections.abc import Callable
from dataclasses import dataclass
from threading import RLock
from typing import (
    Any,
    Literal,
    Protocol,
    TypeVar,
)

from starlette.types import Message


@functools.lru_cache(maxsize=8)
def _parse_trusted_proxies(raw: str) -> tuple[ipaddress._BaseNetwork, ...]:
    """Parse a raw ``TRUSTED_PROXIES`` value into ip_network objects.

    Memoized on the raw string: a stable config is parsed once rather than on
    every request, while a changed env value (e.g. across tests) is a distinct
    cache key that re-parses. Malformed input raises and is *not* cached
    (``lru_cache`` never caches exceptions), so bad config keeps failing closed.
    """
    if not raw:
        return ()
    nets: list[ipaddress._BaseNetwork] = []
    for part in (p.strip() for p in raw.split(",") if p.strip()):
        if part == "*" or "*" in part:
            raise ValueError(
                f"TRUSTED_PROXIES rejects wildcard entries: {part!r}. "
                "Use explicit CIDRs (e.g. 10.0.0.0/8)."
            )
        try:
            nets.append(ipaddress.ip_network(part, strict=False))
        except ValueError as e:
            raise ValueError(f"TRUSTED_PROXIES entry {part!r}: {e}") from e
    return tuple(nets)


# The public name: an extension that believes headers only from its own
# list of peers (a TLS terminator, an authenticating proxy) parses it here.
parse_trusted_proxies = _parse_trusted_proxies


def address_in(
    peer_host: str | None, networks: tuple[ipaddress._BaseNetwork, ...]
) -> bool:
    """Whether ``peer_host`` (the connection's peer, as the ASGI server
    reports it) is an address inside one of ``networks``. A missing or
    unparseable peer is in none."""
    if not peer_host:
        return False
    try:
        peer = ipaddress.ip_address(peer_host)
    except ValueError:
        return False
    return any(peer in network for network in networks)


def peer_is_trusted(peer_host: str | None, raw_networks: str) -> bool:
    """Whether ``peer_host`` is in the comma-separated ``raw_networks``
    (addresses or CIDRs, as ``TRUSTED_PROXIES``). An empty list trusts no
    one; a malformed one (or a wildcard) raises ValueError, which a caller
    answers as a misconfiguration that trusts no one."""
    return address_in(peer_host, _parse_trusted_proxies(raw_networks.strip()))


class RepeatedHeader(ValueError):
    """A header that must have one value was sent more than once."""


def single_header(headers: Any, name: str) -> str | None:
    """The one value of header ``name`` in ``headers`` (a Starlette
    ``Headers``), or None when absent. RepeatedHeader when it is sent more
    than once: a proxy that appends instead of replacing a header it
    vouches for would put the client's own value first."""
    values: list[str] = headers.getlist(name)
    if len(values) > 1:
        raise RepeatedHeader(f"{name} was sent more than once")
    return values[0] if values else None


def _trusted_proxy_networks() -> list[ipaddress._BaseNetwork]:
    """Return the parsed TRUSTED_PROXIES networks (empty unless configured).

    Delegates to the raw-string-memoized :func:`_parse_trusted_proxies` so the
    hot per-request path (:func:`_peer_is_trusted_proxy`) does not re-parse the
    environment on every call.
    """
    raw = (os.environ.get("TRUSTED_PROXIES") or "").strip()
    return list(_parse_trusted_proxies(raw))


def _peer_is_trusted_proxy(peer_host: str | None) -> bool:
    """Return True iff the immediate connection peer is in TRUSTED_PROXIES."""
    return address_in(peer_host, tuple(_trusted_proxy_networks()))


from zephyrex.lib.Logging import logger
from zephyrex.lib.RequestBody import route_body_limit
from zephyrex.lib.RoutePath import route_path

__all__ = [
    "DEFAULT_AUTH_RATE_LIMIT",
    "DEFAULT_MAX_BODY_BYTES",
    "configured_max_body_bytes",
    "request_body_cap",
    "send_body_too_large",
    "DEFAULT_MUTATING_RATE_LIMIT",
    "DEFAULT_READ_RATE_LIMIT",
    "AnomalyDetector",
    "BodySizeLimitMiddleware",
    "CORSPolicyError",
    "LockoutPolicy",
    "InMemoryLockoutBackend",
    "LockoutBackend",
    "LockoutTracker",
    "NoOpAnomalyDetector",
    "RateLimitExceeded",
    "RateLimitMiddleware",
    "RateLimitScope",
    "SecurityHeadersMiddleware",
    "compare_api_key",
    "discover_rate_limited_routes",
    "parse_cors_origins",
    "parse_rate_spec",
    "rate_limit",
    "register_rate_limited_route",
    "reset_lockout_state",
    "reset_rate_limit_state",
    "resolve_client_ip",
    "FORWARDED_ALLOW_IPS_DEFAULT",
    "forwarded_allow_ips",
    "forwarded_allow_networks",
    "forwarded_allow_ips_hazard",
    "resolve_principal_from_api_key",
    "rate_limit_counter",
    "set_lockout_backend",
    "set_rate_limit_counter",
    "within_limit",
    "validate_cors_config",
]


async def _send_asgi_error(
    send, status: int, detail: str, extra_headers: list | None = None
) -> None:
    """Send a JSON error response at the ASGI layer."""
    import json as _json

    body = _json.dumps({"detail": detail}).encode("utf-8")
    headers = [
        (b"content-type", b"application/json"),
        (b"content-length", str(len(body)).encode("ascii")),
    ]
    if extra_headers:
        headers.extend(extra_headers)
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body})


# H-4 — strict response-header defaults for an HTTP JSON API. Operators
# override per deployment via the ``SECURITY_HEADERS_*`` env vars; defaults
# are conservative because the alternative is shipping permissive values
# baked into core. CSP is intentionally narrow (``default-src 'none'``) —
# this surface is JSON, not HTML; pages that need CSP relaxation should
# either declare their own header at the route level or adjust the env.
_DEFAULT_SECURITY_HEADERS: dict[str, str] = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "Permissions-Policy": "interest-cohort=()",
    "X-API-Version": "v1",
    "Vary": "Accept, Authorization",
    "Content-Security-Policy": (
        "default-src 'none'; frame-ancestors 'none'; base-uri 'none'"
    ),
    # HSTS is only meaningful over TLS; the middleware only emits it when
    # ``APP_ENV=production`` (see ``SecurityHeadersMiddleware``).
    "Strict-Transport-Security": "max-age=31536000; includeSubDomains",
}


# M-1 — default cap for request bodies. 10 MiB is large enough for typical
# JSON payloads and small file-uploads; larger uploads must opt out
# explicitly per route (e.g. via a streaming-multipart provider in an
# extension). Configurable via ``MAX_REQUEST_BODY_BYTES``.
DEFAULT_MAX_BODY_BYTES: int = 10 * 1024 * 1024


def configured_max_body_bytes() -> int:
    """The global request-body cap: ``MAX_REQUEST_BODY_BYTES``, or
    ``DEFAULT_MAX_BODY_BYTES`` when it is unset or not a number. Zero or less
    disables the cap."""
    raw = os.environ.get("MAX_REQUEST_BODY_BYTES")
    if raw is None:
        return DEFAULT_MAX_BODY_BYTES
    try:
        return int(raw)
    except ValueError:
        return DEFAULT_MAX_BODY_BYTES


def request_body_cap(scope: Any, global_cap: int) -> int | None:
    """The most bytes this request's body may carry: the global cap, raised
    for a route that declares more (``@custom_route(max_body_bytes=)``), or
    None when the global cap is disabled."""
    if global_cap <= 0:
        return None
    return max(global_cap, route_body_limit(scope) or 0)


def _with_vary(
    raw: list[tuple[bytes, bytes]], required: str
) -> list[tuple[bytes, bytes]]:
    """``raw`` with a single ``Vary`` naming every field it already varied on
    plus each of ``required``. ``Vary`` is a list: a layer that varies on
    ``Origin`` must not stop the response varying on ``Authorization``."""
    fields: list[str] = []
    rest: list[tuple[bytes, bytes]] = []
    for key, value in raw:
        if key.decode("latin-1").lower() == "vary":
            fields.extend(value.decode("latin-1").split(","))
        else:
            rest.append((key, value))
    fields.extend(required.split(","))
    merged: dict[str, str] = {}
    for field in (f.strip() for f in fields):
        if field:
            merged.setdefault(field.lower(), field)
    return rest + [(b"vary", ", ".join(merged.values()).encode("latin-1"))]


class SecurityHeadersMiddleware:
    """ASGI middleware that injects strict response headers (H-4).

    Mounted unconditionally by ``app.py``. Defaults come from
    ``_DEFAULT_SECURITY_HEADERS``; operators can override individual
    values via env vars of the form ``SECURITY_HEADER_<UPPER_NAME>``
    (e.g. ``SECURITY_HEADER_CONTENT_SECURITY_POLICY``). HSTS is only
    emitted in production because dev/test deployments commonly run
    over plain HTTP and a Strict-Transport-Security header on an HTTP
    response is ignored anyway but introduces deployment foot-guns.
    """

    def __init__(self, app: Any) -> None:
        self.app = app
        self._headers = self._resolve_headers()
        self._strip_server = os.environ.get("SECURITY_STRIP_SERVER_HEADER", "1") != "0"

    @staticmethod
    def _resolve_headers() -> dict[str, str]:
        headers = dict(_DEFAULT_SECURITY_HEADERS)
        from zephyrex.lib.Environment import is_production as _is_prod

        if not _is_prod():
            headers.pop("Strict-Transport-Security", None)
        for name in list(headers.keys()):
            override = os.environ.get(
                "SECURITY_HEADER_" + name.upper().replace("-", "_")
            )
            if override is not None:
                if override == "":
                    headers.pop(name, None)
                else:
                    headers[name] = override
        return headers

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        headers_to_add = self._headers
        strip_server = self._strip_server

        async def send_wrapper(message):
            if message.get("type") == "http.response.start":
                raw = list(message.get("headers") or [])
                existing_lower = {k.decode("latin-1").lower() for k, _ in raw}
                if strip_server:
                    raw = [
                        (k, v)
                        for k, v in raw
                        if k.decode("latin-1").lower() != "server"
                    ]
                for name, value in headers_to_add.items():
                    if name.lower() == "vary":
                        raw = _with_vary(raw, value)
                    elif name.lower() not in existing_lower:
                        raw.append((name.encode("latin-1"), value.encode("latin-1")))
                message["headers"] = raw
            await send(message)

        await self.app(scope, receive, send_wrapper)


class BodySizeLimitMiddleware:
    """ASGI middleware that enforces a max request body size (M-1).

    Two enforcement paths:
      1. Trust ``Content-Length`` when present; reject the request with
         ``413 Payload Too Large`` before forwarding to the app.
      2. For chunked / unknown-length bodies, count bytes as they stream
         in via ``receive`` and reject if the running total exceeds the
         cap.

    The cap is configurable via ``MAX_REQUEST_BODY_BYTES``. Set the value
    to ``0`` (or any non-positive integer) to disable enforcement; this
    is the escape hatch for routes that intentionally stream very large
    objects (object-storage providers, federation mirrors). The default
    is ``DEFAULT_MAX_BODY_BYTES``.

    A route that declares a larger cap (``@custom_route(max_body_bytes=)``,
    a file upload) is held to its own instead, looked up only for a body
    that passes the global cap, so every other route keeps it.
    """

    def __init__(self, app: Any, max_bytes: int | None = None) -> None:
        self.app = app
        self.max_bytes = configured_max_body_bytes() if max_bytes is None else max_bytes

    async def __call__(self, scope, receive, send):
        if self.max_bytes is None or self.max_bytes <= 0:
            await self.app(scope, receive, send)
            return
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        global_cap = self.max_bytes
        # The cap this request is held to: the global one, raised for a route
        # that declares more, looked up once and only past the global cap.
        allowed: dict[str, int] = {}

        def cap() -> int:
            if "bytes" not in allowed:
                allowed["bytes"] = request_body_cap(scope, global_cap) or global_cap
            return allowed["bytes"]

        for raw_name, raw_value in scope.get("headers") or []:
            if raw_name.decode("latin-1").lower() == "content-length":
                try:
                    declared = int(raw_value.decode("latin-1"))
                except ValueError:
                    declared = -1
                if declared > global_cap and declared > cap():
                    await send_body_too_large(send)
                    return
                break

        running = {"total": 0, "refused": False}

        async def receive_wrapper():
            message = await receive()
            if message.get("type") == "http.request":
                body = message.get("body") or b""
                running["total"] += len(body)
                if running["total"] > global_cap and running["total"] > cap():
                    if not running["refused"]:
                        running["refused"] = True
                        await send_body_too_large(send)
                    return {"type": "http.disconnect"}
            return message

        async def send_wrapper(message):
            # Once refused mid-stream, the 413 is the response: what the app
            # sends after its read fails (an error page) would be a second.
            if not running["refused"]:
                await send(message)

        await self.app(scope, receive_wrapper, send_wrapper)


async def send_body_too_large(send: Any) -> None:
    """Answer 413: the request body is past its cap."""
    await _send_asgi_error(send, 413, "Request body exceeds maximum allowed size")


MAX_JSON_DEPTH: int = 32


# Responses the ETag middleware passes through as they are written.
STREAM_CONTENT_TYPE = b"text/event-stream"


class ETagMiddleware:
    """ASGI middleware that adds ETag headers to GET 200 responses and
    handles conditional requests (If-None-Match → 304).

    A single-record route sets its record's version as the ETag
    (``zephyrex.lib.Preconditions``), which stands alone; every other 200
    gets a weak validator from the SHA-256 of its body. If-None-Match is
    answered against whichever ETag the response carries, by weak
    comparison (RFC 9110 §13.1.2).
    """

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        method = scope.get("method", "").upper()
        if method != "GET":
            await self.app(scope, receive, send)
            return

        if_none_match = None
        for raw_name, raw_value in scope.get("headers") or []:
            if raw_name.decode("latin-1").lower() == "if-none-match":
                if_none_match = raw_value.decode("latin-1")
                break

        response_started = {"status": 0, "headers": []}
        body_parts: list[bytes] = []
        # A stream (server-sent events) never ends, so it has no body to validate:
        # it goes out as it is written instead of waiting for an end that never comes.
        streaming = False

        async def capture_send(message):
            nonlocal streaming
            if streaming:
                await send(message)
                return
            if message.get("type") == "http.response.start":
                headers = list(message.get("headers") or [])
                if any(
                    key.lower() == b"content-type"
                    and value.lower().startswith(STREAM_CONTENT_TYPE)
                    for key, value in headers
                ):
                    streaming = True
                    await send(message)
                    return
                response_started["status"] = message.get("status", 200)
                response_started["headers"] = headers
                return
            if message.get("type") == "http.response.body":
                body_parts.append(message.get("body") or b"")
                if not message.get("more_body", False):
                    status = response_started["status"]
                    headers = response_started["headers"]
                    full_body = b"".join(body_parts)

                    if status == 200 and full_body:
                        # A route that set its own ETag (a single record's
                        # version) owns the validator; any other answer is
                        # validated by a hash of its body. Both answer
                        # If-None-Match.
                        etag = next(
                            (
                                value.decode("latin-1")
                                for key, value in headers
                                if key.lower() == b"etag"
                            ),
                            None,
                        )
                        if etag is None:
                            import hashlib

                            digest = hashlib.sha256(full_body).hexdigest()[:16]
                            etag = f'W/"{digest}"'
                            headers.append((b"etag", etag.encode("latin-1")))

                        from zephyrex.lib.Preconditions import none_match_hits

                        if if_none_match and none_match_hits(if_none_match, etag):
                            await send(
                                {
                                    "type": "http.response.start",
                                    "status": 304,
                                    "headers": [
                                        (k, v)
                                        for k, v in headers
                                        if k.decode("latin-1").lower()
                                        not in ("content-length", "content-type")
                                    ],
                                }
                            )
                            await send({"type": "http.response.body", "body": b""})
                            return

                    await send(
                        {
                            "type": "http.response.start",
                            "status": status,
                            "headers": headers,
                        }
                    )
                    await send({"type": "http.response.body", "body": full_body})
                return

        await self.app(scope, receive, capture_send)


class RequestSmugglingMiddleware:
    """Reject requests that set both Transfer-Encoding and Content-Length.

    HTTP request smuggling exploits front-end/back-end disagreement on
    which header determines the body boundary. Rejecting the ambiguity
    eliminates the attack surface.
    """

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        has_te = False
        has_cl = False
        for raw_name, _ in scope.get("headers") or []:
            name = raw_name.decode("latin-1").lower()
            if name == "transfer-encoding":
                has_te = True
            elif name == "content-length":
                has_cl = True

        if has_te and has_cl:
            body = json.dumps(
                {"detail": "Conflicting Transfer-Encoding and Content-Length headers"}
            ).encode("utf-8")
            await send(
                {
                    "type": "http.response.start",
                    "status": 400,
                    "headers": [
                        (b"content-type", b"application/json"),
                        (b"content-length", str(len(body)).encode("ascii")),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": body})
            return

        await self.app(scope, receive, send)


_STRIPPED_HEADERS: frozenset = frozenset(
    {
        b"x-original-url",
        b"x-rewrite-url",
        b"x-original-host",
        b"x-forwarded-server",
        b"x-forwarded-prefix",
        b"x-http-method-override",
        b"x-method-override",
        b"x-http-method",
    }
)


class ProxyHeaderSanitizationMiddleware:
    """Strip headers that reverse proxies may use to override routing.

    ``X-Original-URL`` and ``X-Rewrite-URL`` allow an attacker to
    request a permitted path while directing the backend to process a
    restricted one. Stripping at the ASGI layer ensures no downstream
    middleware or handler sees them.
    """

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") == "http":
            raw_headers = scope.get("headers") or []
            cleaned = [
                (name, val)
                for name, val in raw_headers
                if name.lower() not in _STRIPPED_HEADERS
            ]
            if len(cleaned) != len(raw_headers):
                scope = {**scope, "headers": cleaned}
        await self.app(scope, receive, send)


class PathSanitizationMiddleware:
    """ASGI middleware that rejects request paths containing null bytes
    or path-traversal sequences (``..``).

    Null bytes in URLs can confuse C-backed path parsers and cause 500s.
    Traversal sequences in API resource IDs should never resolve — they
    indicate an attack, not a valid resource path.
    """

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        path: str = scope.get("path", "")
        if "\x00" in path or "%00" in path or ".." in path:
            await self._send_400(send, path)
            return

        await self.app(scope, receive, send)

    @staticmethod
    async def _send_400(send, path: str) -> None:
        await _send_asgi_error(send, 400, "Invalid characters in request path")


# A JSON string literal: to its closing quote, or to the end of the body when
# it is never closed. Escapes skip the character after the backslash. Each
# alternative consumes something and the tail always matches, so a failed
# match never backtracks.
_JSON_STRING = re.compile(rb'"(?:[^"\\]+|\\.)*(?:"|\\?\Z)', re.DOTALL)
_NOT_A_BRACKET = bytes(b for b in range(256) if b not in b"{}[]")


class JSONDepthMiddleware:
    """ASGI middleware that rejects JSON request bodies nested beyond
    ``MAX_JSON_DEPTH`` levels.

    Prevents stack overflow and excessive memory allocation from
    adversarial deeply-nested payloads. Inspects every body FastAPI would
    parse as JSON: a JSON content-type, or none at all (#281).
    """

    def __init__(self, app: Any, max_depth: int = MAX_JSON_DEPTH) -> None:
        self.app = app
        self.max_depth = max_depth

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        content_type = ""
        for raw_name, raw_value in scope.get("headers") or []:
            if raw_name.decode("latin-1").lower() == "content-type":
                content_type = raw_value.decode("latin-1").lower()
                break

        # FastAPI parses a body sent without a Content-Type as JSON, so a
        # missing header must not skip the scan (#281).
        if content_type and "json" not in content_type:
            await self.app(scope, receive, send)
            return

        # Read the whole body (BodySizeLimit, outside this guard, bounds it)
        # and judge it before the app runs. A too-deep body is answered 400
        # here and the app is never called. The guard used to hand the app
        # an http.disconnect and wait for its body read to raise; where it
        # didn't (a sync endpoint on the runner's Starlette), the request
        # never completed and its worker hung.
        messages: list[Message] = []
        chunks: list[bytes] = []
        while True:
            message = await receive()
            messages.append(message)
            if message.get("type") != "http.request":
                break
            chunks.append(message.get("body") or b"")
            if not message.get("more_body", False):
                break

        body = b"".join(chunks)
        if body and self._exceeds_depth(body):
            await self._send_400(send)
            return

        pending = iter(messages)

        async def replay() -> Message:
            message: Message
            for message in pending:
                return message
            message = await receive()
            return message

        await self.app(scope, replay, send)

    def _exceeds_depth(self, body: bytes) -> bool:
        """Whether the body nests deeper than ``max_depth``. Brackets inside
        string literals don't count: counted, closing ones would pre-pay for
        deeper real nesting, and opening ones would refuse legitimate text
        (#281).

        Nesting can't pass the number of opening brackets, so most bodies
        are cleared by two counts. Otherwise string literals and every byte
        but a bracket are dropped in C (a regex and ``bytes.translate``) and
        only the brackets are walked in Python."""
        if body.count(b"{") + body.count(b"[") <= self.max_depth:
            return False
        brackets = _JSON_STRING.sub(b"", body).translate(None, _NOT_A_BRACKET)
        depth = 0
        for ch in brackets:
            if ch in (123, 91):  # '{' or '['
                depth += 1
                if depth > self.max_depth:
                    return True
            else:  # '}' or ']'
                depth -= 1
        return False

    @staticmethod
    async def _send_400(send) -> None:
        await _send_asgi_error(
            send,
            400,
            f"Request body exceeds maximum JSON nesting depth ({MAX_JSON_DEPTH})",
        )


import hmac as _hmac


def compare_api_key(submitted: str | None, expected: str | None) -> bool:
    """Constant-time comparison for API keys (H-3).

    Returns ``False`` for empty/None inputs — never let a misconfigured
    deployment with an unset ``ROOT_API_KEY`` accept any client value.
    """
    if not submitted or not expected:
        return False
    submitted_b = submitted.encode("utf-8") if isinstance(submitted, str) else submitted
    expected_b = expected.encode("utf-8") if isinstance(expected, str) else expected
    return _hmac.compare_digest(submitted_b, expected_b)


def resolve_principal_from_api_key(api_key: str | None) -> str | None:
    """Map a submitted API key to one of (ROOT_ID, SYSTEM_ID, TEMPLATE_ID).

    Returns ``None`` when no key matches. Single source of truth for
    REST, GraphQL, and the Pydantic2FastAPI factory (H-6) — all three
    used to disagree on which keys map to which principal.
    """
    if not api_key:
        return None
    from zephyrex.lib.Environment import env

    candidates = (
        ("ROOT_API_KEY", "ROOT_ID"),
        ("SYSTEM_API_KEY", "SYSTEM_ID"),
        ("TEMPLATE_API_KEY", "TEMPLATE_ID"),
    )
    for key_var, id_var in candidates:
        configured = env(key_var)
        if compare_api_key(api_key, configured):
            return env(id_var)
    return None


def resolve_client_ip(request_or_headers, peer_host: str | None = None) -> str | None:
    """Return the client IP, honouring `X-Forwarded-For` only when the
    immediate peer is a configured trusted proxy (H-7).

    Accepts either a Starlette/FastAPI ``Request``-shaped object (with
    ``client.host`` and ``headers``) or a plain mapping of headers when
    the caller already extracted the peer host.
    """
    if peer_host is None:
        client = getattr(request_or_headers, "client", None)
        peer_host = getattr(client, "host", None) if client else None
        if peer_host is None and hasattr(request_or_headers, "client") is False:
            # Plain header mapping path; no peer info available.
            peer_host = None
    if hasattr(request_or_headers, "headers"):
        headers = request_or_headers.headers
        get_header = headers.get
    else:
        get_header = lambda k, default=None: request_or_headers.get(k, default)

    if _peer_is_trusted_proxy(peer_host):
        forwarded = _first_untrusted_hop(get_header("X-Forwarded-For", "") or "")
        if forwarded:
            return forwarded
    return peer_host


def _first_untrusted_hop(x_forwarded_for: str) -> str | None:
    """The client a chain of trusted proxies vouches for: walking
    ``X-Forwarded-For`` from the right (the hop nearest us), the first
    address that is not itself a trusted proxy. Entries to its left were
    written by the client and are never believed: a proxy that appends
    (nginx ``$proxy_add_x_forwarded_for``) sends ``<anything>, <client>``.
    A malformed hop ends the walk at the last address vouched for; with
    every hop trusted, the leftmost is the client. As uvicorn's
    ``ProxyHeadersMiddleware`` reads it."""
    hops = [hop.strip() for hop in x_forwarded_for.split(",") if hop.strip()]
    vouched: str | None = None
    for hop in reversed(hops):
        try:
            ipaddress.ip_address(hop)
        except ValueError:
            return vouched
        if not _peer_is_trusted_proxy(hop):
            return hop
        vouched = hop
    return vouched


# uvicorn's own default for FORWARDED_ALLOW_IPS.
FORWARDED_ALLOW_IPS_DEFAULT = "127.0.0.1"


def forwarded_allow_ips(configured: str | None = None) -> str:
    """The peers uvicorn believes ``X-Forwarded-For`` from: ``configured``
    (run()'s ``forwarded_allow_ips``), else the ``FORWARDED_ALLOW_IPS``
    environment variable, else uvicorn's default."""
    if configured is not None:
        return configured
    return os.environ.get("FORWARDED_ALLOW_IPS", FORWARDED_ALLOW_IPS_DEFAULT)


def forwarded_allow_networks(
    raw: str,
) -> tuple[bool, tuple[ipaddress._BaseNetwork, ...]]:
    """``FORWARDED_ALLOW_IPS`` read as uvicorn reads it: whether it trusts
    every peer (``*``, or a network of every address), and its networks.
    Entries that are not addresses (a unix socket path) are left out."""
    wildcard = False
    networks: list[ipaddress._BaseNetwork] = []
    for part in (p.strip() for p in raw.split(",") if p.strip()):
        if "*" in part:
            wildcard = True
            continue
        try:
            network = ipaddress.ip_network(part, strict=False)
        except ValueError:
            continue
        if network.prefixlen == 0:
            wildcard = True
        networks.append(network)
    return wildcard, tuple(networks)


def forwarded_allow_ips_hazard(raw: str) -> str | None:
    """Why ``raw`` as ``FORWARDED_ALLOW_IPS`` is unsafe, or None. Trusting
    every peer's ``X-Forwarded-For`` lets any client choose the address the
    app sees: it evades the per-address rate limits and lockouts, and can
    pose as a trusted proxy (proxy_auth_consumer)."""
    wildcard, _ = forwarded_allow_networks(raw)
    if not wildcard:
        return None
    return (
        f"FORWARDED_ALLOW_IPS={raw!r} believes X-Forwarded-For from every "
        "peer: any client can choose the address the app sees, evading the "
        "per-address rate limits and lockouts and posing as a trusted proxy. "
        "Name only the proxies in front of this server"
    )


# ---------------------------------------------------------------------------
# Documented per-endpoint-shape defaults.
#
# Operators may override on a per-route basis via `@rate_limit(...)`; these
# constants exist so each new endpoint does not invent a fresh limit.
# ---------------------------------------------------------------------------

DEFAULT_AUTH_RATE_LIMIT = "10/min"
DEFAULT_MUTATING_RATE_LIMIT = "60/min"
DEFAULT_READ_RATE_LIMIT = "600/min"


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class CORSPolicyError(ValueError):
    """Raised when a CORS configuration is rejected by `validate_cors_config`.

    Subclass of `ValueError` so existing FastAPI startup-error handlers
    surface a 500 with a clear message. Operators should fix the configured
    `APP_CORS_ALLOWED_ORIGINS` env var or `APP_ENV` rather than catching this.
    """


class RateLimitExceeded(Exception):
    """Raised by enforcement code when a `@rate_limit` budget is exhausted.

    Carries `retry_after_seconds` so the FastAPI middleware can render a 429
    with a `Retry-After` header.
    """

    def __init__(
        self,
        message: str = "Rate limit exceeded",
        *,
        retry_after_seconds: float | None = None,
        scope: str | None = None,
        actor_key: str | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.retry_after_seconds = retry_after_seconds
        self.scope = scope
        self.actor_key = actor_key


# ---------------------------------------------------------------------------
# CORS validation (Item 71a)
# ---------------------------------------------------------------------------


_URL_SHAPE = re.compile(r"^https?://[A-Za-z0-9._\-]+(:[0-9]+)?(/.*)?$")


def parse_cors_origins(env_value: str) -> list[str]:
    """Split a comma-separated `APP_CORS_ALLOWED_ORIGINS` env value.

    Trims whitespace, drops empty entries, and validates that each non-`*`
    origin parses as `scheme://host[:port]`. Raises `CORSPolicyError` on
    a malformed entry; this is fail-fast at startup, not request-time.
    """
    if env_value is None:
        return []

    parts = [p.strip() for p in env_value.split(",")]
    parts = [p for p in parts if p]

    for part in parts:
        if part == "*":
            continue
        if not _URL_SHAPE.match(part):
            raise CORSPolicyError(
                f"Malformed CORS origin {part!r}. "
                "Expected scheme://host[:port] (e.g., https://app.example.com)."
            )
    return parts


def validate_cors_config(
    allow_origins: list[str],
    allow_credentials: bool,
    app_env: str,
) -> None:
    """Reject insecure CORS combinations at app boot.

    Two explicit denials, in priority order:

    1. `allow_credentials=True` with `*` in `allow_origins` is RFC-violating
       — browsers will treat the response as `null` origin regardless. Reject
       in every environment.
    2. `app_env == "production"` with `*` in `allow_origins` is rejected even
       without credentials, because production deployments must declare an
       explicit allowlist (`APP_CORS_ALLOWED_ORIGINS`).

    Development environments may continue to use `*` without credentials and
    receive only a startup warning (caller responsibility to log).
    """
    has_wildcard = "*" in (allow_origins or [])

    if allow_credentials and has_wildcard:
        raise CORSPolicyError(
            "CORS misconfiguration: allow_credentials=True is incompatible "
            "with allow_origins=['*']. Browsers will treat the response as "
            "Origin: null. Configure APP_CORS_ALLOWED_ORIGINS with an "
            "explicit comma-separated allowlist."
        )

    if app_env == "production" and has_wildcard:
        raise CORSPolicyError(
            "CORS misconfiguration: APP_ENV=production refuses to start with "
            "allow_origins=['*']. Configure APP_CORS_ALLOWED_ORIGINS with an "
            "explicit comma-separated allowlist of trusted origins."
        )


# ---------------------------------------------------------------------------
# Rate-limit decorator (Item 71b)
# ---------------------------------------------------------------------------


RateLimitScope = Literal[
    "ip",
    "user",
    "tenant",
    "(ip, endpoint)",
    "(user, endpoint)",
]


_UNIT_SECONDS = {
    "s": 1,
    "sec": 1,
    "second": 1,
    "seconds": 1,
    "m": 60,
    "min": 60,
    "minute": 60,
    "minutes": 60,
    "h": 3600,
    "hour": 3600,
    "hours": 3600,
    "d": 86400,
    "day": 86400,
    "days": 86400,
}

_RATE_SPEC = re.compile(r"^\s*(\d+)\s*/\s*([A-Za-z]+)\s*$")


def parse_rate_spec(spec: str) -> tuple[int, int]:
    """Parse a `"100/min"` style rate spec into `(count, window_seconds)`.

    Accepts the units recognized in `_UNIT_SECONDS`. Raises `ValueError` on
    malformed input rather than silently defaulting — the wrong number of
    requests per second is a security issue worth a startup error.
    """
    match = _RATE_SPEC.match(spec or "")
    if not match:
        raise ValueError(
            f"Malformed rate spec {spec!r}. Expected '<count>/<unit>' "
            "(e.g., '100/min', '10/sec', '600/h')."
        )
    count = int(match.group(1))
    unit = match.group(2).lower()
    if unit not in _UNIT_SECONDS:
        raise ValueError(
            f"Unknown rate-spec unit {unit!r}. Known units: "
            f"{sorted(set(_UNIT_SECONDS.keys()))}"
        )
    if count <= 0:
        raise ValueError(f"Rate-spec count must be > 0, got {count}.")
    return count, _UNIT_SECONDS[unit]


F = TypeVar("F", bound=Callable[..., Any])


def rate_limit(spec: str, scope: RateLimitScope = "ip") -> Callable[[F], F]:
    """Annotate a callable with rate-limit metadata.

    The decorator itself does not perform enforcement — it stamps the
    callable with `_rate_limit_spec` and `_rate_limit_scope` attributes
    that downstream FastAPI middleware (or a `RouterMixin` wrapper)
    consumes. Enforcement walks Item 69's `DistributedCounter` when
    available; absent that, the in-process `_InMemoryCounter` provides
    best-effort single-process semantics so tests do not need a Redis.

    Example:
        @rate_limit("10/min", scope="ip")
        async def login(request, body): ...

    Scopes are documented as Literal types; passing an unknown scope is
    accepted by the decorator (it is forwarded to enforcement) but will
    fail at enforcement-time when the scope cannot be resolved to an
    actor key.
    """
    # Validate the spec at decoration time, not at first request.
    count, window_seconds = parse_rate_spec(spec)

    def _decorator(fn: F) -> F:
        # A function takes any attribute; its declared type knows none of these.
        stamped: Any = fn
        stamped._rate_limit_spec = spec
        stamped._rate_limit_count = count
        stamped._rate_limit_window_seconds = window_seconds
        stamped._rate_limit_scope = scope
        return fn

    return _decorator


# ---------------------------------------------------------------------------
# Distributed-counter integration with in-memory fallback
# ---------------------------------------------------------------------------


class _InMemoryCounter:
    """Fallback per-process counter used when Item 69's `DistributedCounter`
    is not yet available.

    Keeps a deque of timestamps per `(scope_actor_key)` and prunes entries
    older than `window_seconds` on each `incr`. Single-process only — multi-
    worker deployments that need cross-process consistency must wire the
    distributed implementation.
    """

    # Every this many increments, keys idle for longer than the longest
    # window seen are dropped, so keys from one-off actors or paths don't
    # accumulate for the life of the process (#276).
    SWEEP_EVERY = 1024

    def __init__(self) -> None:
        self._buckets: dict[str, deque[float]] = defaultdict(deque)
        self._lock = RLock()
        self._max_window = 0
        self._since_sweep = 0

    def incr(self, key: str, window_seconds: int) -> int:
        now = time.monotonic()
        cutoff = now - window_seconds
        with self._lock:
            self._max_window = max(self._max_window, window_seconds)
            self._since_sweep += 1
            if self._since_sweep >= self.SWEEP_EVERY:
                self._sweep(now)
            bucket = self._buckets[key]
            while bucket and bucket[0] < cutoff:
                bucket.popleft()
            bucket.append(now)
            return len(bucket)

    def _sweep(self, now: float) -> None:
        """Drop every key whose newest count is older than any window."""
        self._since_sweep = 0
        idle = now - self._max_window
        stale = [k for k, b in self._buckets.items() if not b or b[-1] < idle]
        for k in stale:
            del self._buckets[k]

    def reset(self, key: str | None = None) -> None:
        with self._lock:
            if key is None:
                self._buckets.clear()
            else:
                self._buckets.pop(key, None)


_inmemory_counter = _InMemoryCounter()


def rate_limit_counter() -> Any:
    """The rate-limit counter in use: the backend wired with
    :func:`set_rate_limit_counter` (Valkey, across processes), else the
    per-process in-memory one. It exposes ``incr(key, window_seconds) ->
    int``, the post-increment count for the sliding window.

    Note: Item 69's `DistributedCounter` is intentionally NOT used here —
    its API is quota-/sliding-window-consumption shaped (`try_consume`),
    not request-counter shaped. Conflating the two would force callers to
    bridge two semantically different primitives in the hot path.
    """
    return _rate_limit_counter or _inmemory_counter


def within_limit(
    key: str, limit: int, window_seconds: int, *, fail_closed: bool
) -> bool:
    """Count one attempt under ``key`` and say whether it is within
    ``limit`` for the window. When the counter is down, ``fail_closed``
    decides: a caller guarding something security-relevant (log access, a
    credential check) passes ``True`` and the attempt is refused; a traffic
    gate (webhooks, the general middleware) passes ``False`` and it goes
    through. Either way the outage is logged."""
    try:
        return int(rate_limit_counter().incr(key, window_seconds)) <= limit
    except Exception as error:
        logger.warning(
            "Rate-limit counter unavailable (%s: %s); %s",
            type(error).__name__,
            error,
            "refusing" if fail_closed else "allowing",
        )
        return not fail_closed


_rate_limit_counter: Any | None = None


def set_rate_limit_counter(counter: Any) -> None:
    """Wire a custom counter backend (e.g. Redis-backed) for multi-process
    consistency. The backend must expose `incr(key: str, window_seconds: int) -> int`
    returning the post-increment count for the sliding window. Pass `None`
    to revert to the in-memory fallback."""
    global _rate_limit_counter
    _rate_limit_counter = counter


# ---------------------------------------------------------------------------
# Lockout policy and tracker (Item 71c)
# ---------------------------------------------------------------------------


@dataclass
class LockoutPolicy:
    """Configuration for brute-force lockout on a per-(actor, flow) basis.

    Attributes:
        failures_per_window: Number of failures within `window_seconds`
            that trigger a lockout. Default 5.
        window_seconds: Sliding window size for failure counting. Default
            900 (15 minutes).
        lockout_seconds: How long the actor is locked out once tripped.
            Default 1800 (30 minutes).
    """

    failures_per_window: int = 5
    window_seconds: int = 900
    lockout_seconds: int = 1800


class LockoutBackend(Protocol):
    """Where lockout state lives: a failure counter and a lock with a time
    to live. One shared by every worker (Valkey) gives each actor the
    policy's budget once, not once per worker."""

    def incr(self, key: str, window_seconds: int) -> int:
        """Count one failure; the count within the sliding window."""

    def lock(self, key: str, seconds: float) -> None:
        """Hold ``key`` locked for ``seconds``."""

    def locked_for(self, key: str) -> float | None:
        """Seconds left on ``key``'s lock, or None when it isn't locked."""

    def clear(self, *keys: str) -> None:
        """Forget ``keys``' counts and locks."""


class InMemoryLockoutBackend:
    """Per-process lockout state: the default, and what a tracker falls
    back to while a shared backend is unreachable."""

    def __init__(self) -> None:
        self._counter = _InMemoryCounter()
        self._until: dict[str, float] = {}
        self._lock = RLock()

    def incr(self, key: str, window_seconds: int) -> int:
        return self._counter.incr(key, window_seconds)

    def lock(self, key: str, seconds: float) -> None:
        with self._lock:
            self._until[key] = time.monotonic() + seconds

    def locked_for(self, key: str) -> float | None:
        now = time.monotonic()
        with self._lock:
            until = self._until.get(key)
            if until is None:
                return None
            if until <= now:
                del self._until[key]
                return None
            return until - now

    def clear(self, *keys: str) -> None:
        with self._lock:
            for key in keys:
                self._counter.reset(key)
                self._until.pop(key, None)


_lockout_backend: LockoutBackend | None = None
# Every tracker made, so a test suite can forget their per-process state.
_trackers: "weakref.WeakSet[LockoutTracker]" = weakref.WeakSet()


def set_lockout_backend(backend: LockoutBackend | None) -> None:
    """Share lockout state across processes (the database_memory extension
    wires Valkey's). Every tracker uses it from then on; ``None`` reverts
    each to its own in-memory state."""
    global _lockout_backend
    _lockout_backend = backend


class LockoutTracker:
    """Tracks failure counts and lockout state per `(actor_key, flow)`.

    A failure is counted in a sliding window of `window_seconds`; when the
    count reaches `failures_per_window` the actor is locked for
    `lockout_seconds`, and the count starts again. The state lives in the
    shared backend when one is wired (:func:`set_lockout_backend`), so
    N workers give an actor the policy's budget once, not N times; without
    one, each tracker keeps its own in-memory state. A shared backend that
    fails is logged and the tracker carries on with its own state for that
    call: never no lockout at all.
    """

    def __init__(self, policy: LockoutPolicy | None = None) -> None:
        self.policy = policy or LockoutPolicy()
        self._local = InMemoryLockoutBackend()
        _trackers.add(self)
        self._warn_if_multi_worker()

    @staticmethod
    def _warn_if_multi_worker() -> None:
        """L-5 — multi-worker deployments without a shared backend get N×
        the brute-force budget per actor (each worker keeps its own
        in-memory counter). Mirror the warning that ``ReplayCache``
        emits so operators see the failure mode at boot rather than
        after a brute-force incident.
        """
        if _lockout_backend is not None:
            return
        try:
            from zephyrex.lib.Environment import env as _env
        except Exception:
            return
        workers_raw = _env("UVICORN_WORKERS") or ""
        try:
            workers = int(workers_raw)
        except (TypeError, ValueError):
            workers = 1
        if workers > 1:
            logger.warning(
                "LockoutTracker is in-memory and per-process; UVICORN_WORKERS=%s "
                "multiplies the effective brute-force budget. Install a shared "
                "backend (set_lockout_backend) before serving production traffic.",
                workers,
            )

    @staticmethod
    def _keys(actor_key: str, flow: str) -> tuple[str, str]:
        return f"lockout:fail:{flow}:{actor_key}", f"lockout:lock:{flow}:{actor_key}"

    def _call(self, use: Callable[[LockoutBackend], Any]) -> Any:
        shared = _lockout_backend
        if shared is not None:
            try:
                return use(shared)
            except Exception as error:
                logger.warning(
                    "Shared lockout backend unavailable (%s: %s); using this "
                    "process's own state",
                    type(error).__name__,
                    error,
                )
        return use(self._local)

    def record_failure(self, actor_key: str, flow: str) -> None:
        """Record a single failed attempt.

        Trips the lockout when the count of failures within the policy's
        sliding window reaches `failures_per_window`. The lockout remains
        in effect for `lockout_seconds` from the trip moment.
        """
        if not actor_key or not flow:
            # Defensive: refuse to silently accept missing keys; an empty
            # actor would coalesce every actor's failures into one bucket.
            raise ValueError("actor_key and flow must be non-empty strings")
        failures, locked = self._keys(actor_key, flow)
        policy = self.policy

        def record(backend: LockoutBackend) -> int:
            count = backend.incr(failures, policy.window_seconds)
            if count >= policy.failures_per_window:
                backend.lock(locked, policy.lockout_seconds)
                backend.clear(failures)
            return count

        count = self._call(record)
        if count >= policy.failures_per_window:
            logger.warning(
                "Lockout tripped",
                extra={
                    "actor_key": actor_key,
                    "flow": flow,
                    "failures": count,
                    "lockout_seconds": policy.lockout_seconds,
                },
            )

    def remaining_lockout_seconds(self, actor_key: str, flow: str) -> float | None:
        """Return seconds remaining on an active lockout, or None."""
        _, locked = self._keys(actor_key, flow)
        remaining: float | None = self._call(lambda backend: backend.locked_for(locked))
        return remaining if remaining and remaining > 0 else None

    def is_locked(self, actor_key: str, flow: str) -> bool:
        """Return True if `(actor_key, flow)` is currently locked out."""
        return self.remaining_lockout_seconds(actor_key, flow) is not None

    def clear(self, actor_key: str, flow: str) -> None:
        """Reset counters and any active lockout for this actor/flow.

        Called on a successful authentication so a user who misremembered
        their password once does not carry that failure into the next
        legitimate attempt's window.
        """
        keys = self._keys(actor_key, flow)
        self._call(lambda backend: backend.clear(*keys))


# ---------------------------------------------------------------------------
# Anomaly detector (Item 71c integration point)
# ---------------------------------------------------------------------------


class AnomalyDetector(ABC):
    """Pluggable hook called on every recorded auth-flow failure.

    Concrete implementations integrate with captcha (hCaptcha, reCAPTCHA),
    step-up MFA (reuses Item 18's freshness gate), or SIEM alerting (reuses
    Item 85's `ErrorReporter`). Each auth flow calls `report_failure` after
    `LockoutTracker.record_failure`; the detector decides whether to escalate.
    """

    @abstractmethod
    def report_failure(self, actor_key: str, flow: str) -> None:
        """Report a single failure event."""


class NoOpAnomalyDetector(AnomalyDetector):
    """Default detector that records the failure and does nothing else.

    Used when no captcha / step-up / SIEM is wired. Logs at debug level so
    operators can confirm the integration point fires without flooding logs.
    """

    def report_failure(self, actor_key: str, flow: str) -> None:
        logger.debug(
            "Auth-flow failure recorded (no-op anomaly detector)",
            extra={"actor_key": actor_key, "flow": flow},
        )


# ---------------------------------------------------------------------------
# Rate-limit registry + FastAPI middleware (Item 71b enforcement)
# ---------------------------------------------------------------------------


# Registry maps `(method, path)` -> (count, window_seconds, scope). Populated
# at app startup from `@rate_limit`-decorated handlers. Key is normalized
# `path` (FastAPI's templated form, e.g. `/v1/user/{id}`).
_RATE_LIMIT_REGISTRY: dict[tuple[str, str], tuple[int, int, str]] = {}
# Templated paths, compiled: the middleware runs before routing resolves the
# route, so a request path is matched against these patterns.
# Each entry keeps its template, which keys the counter: keyed on the raw
# path, every distinct parameter value would get a fresh budget (#276).
_TEMPLATED_RATE_LIMITS: dict[
    str, list[tuple[re.Pattern[str], str, tuple[int, int, str]]]
] = {}

# Attributes `@rate_limit` stamps on a callable.
RATE_LIMIT_MARKERS: tuple[str, ...] = (
    "_rate_limit_spec",
    "_rate_limit_count",
    "_rate_limit_window_seconds",
    "_rate_limit_scope",
)


def carry_rate_limit(source: Any, target: Any) -> None:
    """Copy `@rate_limit` metadata from a handler onto the endpoint that
    serves it, so route discovery sees the policy on the mounted endpoint."""
    for marker in RATE_LIMIT_MARKERS:
        if hasattr(source, marker):
            setattr(target, marker, getattr(source, marker))


def _rate_limit_policy(
    method: str, path: str
) -> tuple[tuple[int, int, str], str] | None:
    """The policy for a request, by exact path or templated pattern, with
    the route it counts against: the path itself, or the matched template.

    The limiter runs before content negotiation strips a format suffix, so
    ``/v1/user.yaml`` counts against ``/v1/user``: a suffix can't buy a
    fresh budget."""
    if not _RATE_LIMIT_REGISTRY:
        return None
    from zephyrex.lib.ContentNegotiation import strip_format_suffix

    for candidate in dict.fromkeys((path, strip_format_suffix(path))):
        policy = _RATE_LIMIT_REGISTRY.get((method, candidate))
        if policy is not None:
            return policy, candidate
        for pattern, template, templated_policy in _TEMPLATED_RATE_LIMITS.get(
            method, []
        ):
            if pattern.match(candidate):
                return templated_policy, template
    return None


def register_rate_limited_route(
    method: str, path: str, count: int, window_seconds: int, scope: str
) -> None:
    """Register a route's rate-limit policy.

    Called at app-startup time after route discovery — the FastAPI app
    walks every registered route and, when the endpoint callable carries
    `_rate_limit_count`/`_rate_limit_window_seconds`/`_rate_limit_scope`
    attributes (set by `@rate_limit(...)`), records the policy here.
    The middleware looks up `(method, path)` on every request.
    """
    if count <= 0 or window_seconds <= 0:
        raise ValueError(
            f"register_rate_limited_route: count and window_seconds must be > 0 "
            f"(got count={count}, window_seconds={window_seconds})"
        )
    policy = (count, window_seconds, scope)
    _RATE_LIMIT_REGISTRY[(method.upper(), path)] = policy
    if "{" in path:
        from starlette.routing import compile_path

        pattern = compile_path(path)[0]
        templated = _TEMPLATED_RATE_LIMITS.setdefault(method.upper(), [])
        templated[:] = [
            (p, t, pol) for p, t, pol in templated if p.pattern != pattern.pattern
        ]
        templated.append((pattern, path, policy))


def reset_rate_limit_counts() -> None:
    """Forget every request counted so far, keeping the registered policies.

    Test isolation: a test suite drives one app from one client address, so
    counts from earlier tests would otherwise throttle later ones.
    """
    _inmemory_counter.reset()


def reset_lockout_state() -> None:
    """For tests (and a hot reload) only: forget every tracker's failures and
    locks, and unwire any shared lockout backend. Never call it from
    serving code: it lifts every lockout in the process.

    The trackers are process-wide (``UserManager``'s password login, MFA
    verify, LDAP) and every test logs in from the same client address, so
    failures one test records would lock the next one out. A backend wired
    by a test (``wire_framework_backends`` over a mock client) would
    otherwise outlive it and answer for every tracker after it.
    """
    global _lockout_backend
    _lockout_backend = None
    for tracker in list(_trackers):
        tracker._local = InMemoryLockoutBackend()


def reset_rate_limit_state() -> None:
    """Test helper: clear the registry, the in-memory counter, and any
    installed counter backend override.

    Each test that exercises rate-limit enforcement should call this in
    setup so previous tests do not bleed counter state. The registry is
    also cleared so a `@rate_limit("1/min")` decorator stamped in one test
    does not gate the same path in the next.

    The pluggable counter override (`set_rate_limit_counter`, e.g. the Valkey
    backend wired by the database_memory extension's ``wire_framework_backends``) is reverted
    to ``None`` as well: otherwise resetting only ``_inmemory_counter`` leaves
    a stale/foreign backend active, and enforcement counts bleed across tests
    (an installed backend made ``test_429_after_limit`` under-count and return
    200 instead of 429 under parallel load).
    """
    global _rate_limit_counter
    _RATE_LIMIT_REGISTRY.clear()
    _TEMPLATED_RATE_LIMITS.clear()
    _inmemory_counter.reset()
    _rate_limit_counter = None


def _resolve_actor_key(scope: str, request: Any) -> str | None:
    """Compute the actor identity for a `(scope, request)` pair.

    Returns None when the scope cannot be resolved (e.g. `user` scope on an
    unauthenticated request). Caller decides what to do with None — the
    middleware skips enforcement so an anonymous request is never refused
    by a `scope='user'` rule it cannot satisfy.
    """
    if scope == "ip" or scope == "(ip, endpoint)":
        # Spoof-safe client IP via the canonical SSOT: X-Forwarded-For is
        # honoured only when the immediate peer is a configured trusted proxy,
        # so an attacker cannot rotate IPs to defeat per-IP rate limits or login
        # throttling. Routing through resolve_client_ip (instead of the old
        # inline copy) means any hardening of that rule now covers the rate
        # limiter automatically.
        host = resolve_client_ip(request)
        if not host:
            return None
        return f"ip:{host}" if scope == "ip" else f"ip:{host}:{request.url.path}"

    if scope == "user" or scope == "(user, endpoint)":
        # RequestContext is the canonical user-id source per LIB.RequestContext.md.
        try:
            from zephyrex.lib.RequestContext import get_request_user

            user = get_request_user()
            uid = user.get("user_id") if isinstance(user, dict) else None
        except Exception:
            uid = None
        if not uid:
            return None
        return f"user:{uid}" if scope == "user" else f"user:{uid}:{request.url.path}"

    if scope == "tenant":
        # Fail closed: a route author requesting tenant-scoped rate limits
        # has explicitly required tenant context. Returning None would skip
        # enforcement and let any header that breaks context resolution
        # bypass the limit. Use a sentinel so the middleware can refuse.
        try:
            from zephyrex.lib.RequestContext import get_request_user

            user = get_request_user()
            tid = user.get("team_id") if isinstance(user, dict) else None
        except Exception:
            tid = None
        if not tid:
            return "tenant:__unresolved__"
        return f"tenant:{tid}"

    return None


class RateLimitMiddleware:
    """ASGI middleware that enforces `@rate_limit`-stamped policies.

    Lookups are O(1) on `(method, path)` from the registry. On a hit, the
    middleware computes the actor key (`scope`-dependent), increments the
    counter, and returns HTTP 429 with `Retry-After` if the count exceeds
    the policy. On a miss, the request flows untouched.

    Multi-process deployments must wire `DistributedCounter` from Item 69
    via `rate_limit_counter()` for cross-process consistency. Single-process
    deployments and tests get correct semantics from the in-memory fallback.

    Attaches `request.state.rate_limited` (the `(count_used, count_limit)`
    tuple) for downstream handlers / logging that want to introspect.
    """

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(
        self, scope_dict: dict[str, Any], receive: Any, send: Any
    ) -> None:
        if scope_dict.get("type") != "http":
            await self.app(scope_dict, receive, send)
            return

        method = scope_dict.get("method", "").upper()
        # Routes name the app's own paths: under a root path the ASGI path
        # carries its prefix, which would match no policy.
        path = route_path(scope_dict)
        # Middleware runs before routing, so templated routes are matched by
        # pattern rather than through a resolved route.
        matched = _rate_limit_policy(method, path)

        if matched is None:
            await self.app(scope_dict, receive, send)
            return

        (count_limit, window_seconds, rl_scope), route = matched

        # Build a tiny request facade for `_resolve_actor_key`. Avoids
        # importing FastAPI's Request here so the module stays lightweight.
        class _Req:
            client = type(
                "_C",
                (),
                {
                    "host": (
                        scope_dict.get("client", (None, None))[0]
                        if scope_dict.get("client")
                        else None
                    )
                },
            )()
            headers = {
                k.decode("latin-1").title(): v.decode("latin-1")
                for k, v in scope_dict.get("headers", [])
            }
            url = type("_U", (), {"path": path})()

        actor = _resolve_actor_key(rl_scope, _Req)
        if actor is None:
            # Cannot resolve actor (e.g. user-scope on anonymous request).
            # Skip enforcement rather than refuse a request the rule cannot
            # gate; the alternative is to reject every anonymous user
            # because of a scope mis-pick by the route author.
            await self.app(scope_dict, receive, send)
            return
        if actor == "tenant:__unresolved__":
            # Fail-closed sentinel from `_resolve_actor_key`: tenant-scoped
            # policies require tenant context. Refuse the request rather
            # than let header-crafting bypass the limit.
            from json import dumps as _json_dumps

            body = _json_dumps({"detail": "Tenant scope unresolved"}).encode("utf-8")
            await send(
                {
                    "type": "http.response.start",
                    "status": 401,
                    "headers": [
                        (b"content-type", b"application/json"),
                        (b"content-length", str(len(body)).encode("ascii")),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": body})
            return

        counter = rate_limit_counter()
        key = f"rl:{method}:{route}:{rl_scope}:{actor}"
        try:
            # A backend that counts over the network (Valkey) offers `aincr`,
            # awaited here on the request's loop; the in-memory one counts
            # in place with `incr`.
            aincr = getattr(counter, "aincr", None)
            if aincr is not None:
                current = await aincr(key, window_seconds)
            else:
                current = counter.incr(key, window_seconds)
        except Exception:
            # Counter outage must not take the request path down. Fail open
            # with a logged warning; deployments that need fail-closed wire
            # a `DistributedCounter` whose `incr` is monitored separately.
            logger.warning(
                "Rate-limit counter unavailable; failing open",
                extra={"key": key},
            )
            await self.app(scope_dict, receive, send)
            return

        remaining = max(0, count_limit - current)

        if current > count_limit:
            from json import dumps as _json_dumps

            body = _json_dumps(
                {
                    "detail": "Rate limit exceeded",
                    "scope": rl_scope,
                    "limit": count_limit,
                    "window_seconds": window_seconds,
                }
            ).encode("utf-8")
            await send(
                {
                    "type": "http.response.start",
                    "status": 429,
                    "headers": [
                        (b"content-type", b"application/json"),
                        (b"retry-after", str(window_seconds).encode("ascii")),
                        (
                            b"x-ratelimit-limit",
                            str(count_limit).encode("ascii"),
                        ),
                        (
                            b"x-ratelimit-remaining",
                            b"0",
                        ),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": body})
            return

        _rl_headers = [
            (b"x-ratelimit-limit", str(count_limit).encode("ascii")),
            (b"x-ratelimit-remaining", str(remaining).encode("ascii")),
        ]

        async def _send_with_rl_headers(message: dict[str, Any]) -> None:
            if message.get("type") == "http.response.start":
                headers = list(message.get("headers", []))
                headers.extend(_rl_headers)
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope_dict, receive, _send_with_rl_headers)


def discover_rate_limited_routes(app: Any) -> int:
    """Walk a FastAPI app's router and register every `@rate_limit`-stamped
    endpoint. Returns the number of routes registered. Idempotent — calling
    twice with the same app produces the same registry contents.

    Called from `build_app` after every router has been mounted.
    """
    from fastapi.routing import iter_route_contexts

    count = 0
    # Included routers stay nested in ``app.routes``; iterate the effective
    # routes (full paths) rather than the top level.
    for route in iter_route_contexts(getattr(app, "routes", None) or []):
        endpoint = getattr(route, "endpoint", None)
        if endpoint is None:
            continue
        spec_count = getattr(endpoint, "_rate_limit_count", None)
        if spec_count is None:
            continue
        window = getattr(endpoint, "_rate_limit_window_seconds", None)
        scope = getattr(endpoint, "_rate_limit_scope", None)
        path = getattr(route, "path", None)
        methods = getattr(route, "methods", None) or {"GET"}
        if window is None or scope is None or path is None:
            continue
        for method in methods:
            register_rate_limited_route(
                method=method,
                path=path,
                count=spec_count,
                window_seconds=window,
                scope=scope,
            )
            count += 1
    return count
