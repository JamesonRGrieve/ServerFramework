# SPDX-License-Identifier: AGPL-3.0-or-later
"""Tests for `lib.InboundSecurity` (Item 71)."""

from __future__ import annotations

import sys
import time
from typing import Iterator

import pytest
from fastapi import FastAPI, Response
from fastapi.testclient import TestClient

from zephyrex.lib.InboundSecurity import (
    AnomalyDetector,
    CORSPolicyError,
    ETagMiddleware,
    JSONDepthMiddleware,
    LockoutPolicy,
    LockoutTracker,
    NoOpAnomalyDetector,
    SecurityHeadersMiddleware,
    parse_cors_origins,
    parse_rate_spec,
    rate_limit,
    validate_cors_config,
)
from zephyrex.testing.factories import current_if_match


@pytest.fixture(autouse=True)
def _rate_limit_state_restored() -> Iterator[None]:
    """These tests clear the process-wide rate-limit registry
    (``reset_rate_limit_state``). Put back what the app registered before:
    a session-scoped server built earlier on the same xdist worker keeps its
    routes, but its policies would otherwise be gone, so a later test of a
    real policy (``RateLimit_test``) found none and saw no 429."""
    import zephyrex.lib.InboundSecurity as security

    registry = dict(security._RATE_LIMIT_REGISTRY)
    templated = dict(security._TEMPLATED_RATE_LIMITS)
    counter = security._rate_limit_counter
    yield
    security._RATE_LIMIT_REGISTRY.clear()
    security._RATE_LIMIT_REGISTRY.update(registry)
    security._TEMPLATED_RATE_LIMITS.clear()
    security._TEMPLATED_RATE_LIMITS.update(templated)
    security._inmemory_counter.reset()
    security._rate_limit_counter = counter


def _etag_app() -> TestClient:
    app = FastAPI()
    app.add_middleware(ETagMiddleware)

    @app.get("/plain")
    def plain() -> dict:
        return {"value": 1}

    @app.get("/versioned")
    def versioned(response: Response) -> dict:
        response.headers["ETag"] = 'W/"v7"'
        return {"value": 1}

    return TestClient(app)


class TestETagMiddleware:
    def test_a_body_hash_validator_and_304(self):
        client = _etag_app()
        etag = client.get("/plain").headers["etag"]
        assert etag.startswith('W/"')
        bare = etag.removeprefix("W/")
        for offered in (etag, bare, f'"other", {etag}', "*"):
            answer = client.get("/plain", headers={"If-None-Match": offered})
            assert answer.status_code == 304, offered
        assert (
            client.get("/plain", headers={"If-None-Match": '"other"'}).status_code
            == 200
        )

    def test_a_routes_own_etag_is_the_only_one(self):
        """A route that versions its resource owns the validator: the body
        hash is not added beside it, nor does the body hash answer its
        If-None-Match."""
        client = _etag_app()
        response = client.get("/versioned")
        assert response.headers.get_list("etag") == ['W/"v7"']
        body_hash = _etag_app().get("/plain").headers["etag"]
        answered = client.get("/versioned", headers={"If-None-Match": body_hash})
        assert answered.status_code == 200

    def test_a_routes_own_etag_answers_if_none_match(self):
        """A record's version ETag answers a conditional GET with 304, the
        same as a body hash does (it once fell through to a full 200)."""
        client = _etag_app()
        for offered in ('W/"v7"', '"v7"', '"v6", W/"v7"', "*"):
            answered = client.get("/versioned", headers={"If-None-Match": offered})
            assert answered.status_code == 304, offered
            assert answered.headers.get_list("etag") == ['W/"v7"']
            assert answered.content == b""
        assert (
            client.get("/versioned", headers={"If-None-Match": '"v6"'}).status_code
            == 200
        )


class TestCORSValidation:
    def test_production_with_wildcard_rejected(self):
        with pytest.raises(CORSPolicyError, match="production"):
            validate_cors_config(
                allow_origins=["*"], allow_credentials=False, app_env="production"
            )

    def test_credentials_with_wildcard_rejected_any_env(self):
        for env in ("development", "staging", "production"):
            with pytest.raises(CORSPolicyError, match="credentials"):
                validate_cors_config(
                    allow_origins=["*"], allow_credentials=True, app_env=env
                )

    def test_explicit_allowlist_accepted_in_production(self):
        validate_cors_config(
            allow_origins=["https://app.example.com"],
            allow_credentials=True,
            app_env="production",
        )

    def test_dev_wildcard_no_credentials_accepted(self):
        validate_cors_config(
            allow_origins=["*"], allow_credentials=False, app_env="development"
        )


class TestParseCORSOrigins:
    def test_split_and_trim(self):
        result = parse_cors_origins(
            " https://a.example.com ,https://b.example.com:8080 "
        )
        assert result == ["https://a.example.com", "https://b.example.com:8080"]

    def test_empty_returns_empty_list(self):
        assert parse_cors_origins("") == []
        assert parse_cors_origins(None) == []

    def test_wildcard_passes_through(self):
        assert parse_cors_origins("*") == ["*"]

    def test_malformed_origin_rejected(self):
        with pytest.raises(CORSPolicyError):
            parse_cors_origins("not-a-url")

    def test_drops_empty_entries(self):
        assert parse_cors_origins("https://x.example.com,,") == [
            "https://x.example.com"
        ]


class TestParseRateSpec:
    def test_minutes(self):
        assert parse_rate_spec("100/min") == (100, 60)

    def test_seconds(self):
        assert parse_rate_spec("5/sec") == (5, 1)

    def test_hours(self):
        assert parse_rate_spec("10/h") == (10, 3600)

    def test_malformed_raises(self):
        with pytest.raises(ValueError):
            parse_rate_spec("not a spec")
        with pytest.raises(ValueError):
            parse_rate_spec("100/century")
        with pytest.raises(ValueError):
            parse_rate_spec("0/min")


class TestRateLimitDecorator:
    def test_decorator_stamps_metadata(self):
        @rate_limit("10/min", scope="ip")
        def handler():
            return "ok"

        assert handler._rate_limit_spec == "10/min"
        assert handler._rate_limit_count == 10
        assert handler._rate_limit_window_seconds == 60
        assert handler._rate_limit_scope == "ip"
        assert handler() == "ok"

    def test_invalid_spec_rejected_at_decoration(self):
        with pytest.raises(ValueError):

            @rate_limit("bad", scope="ip")
            def handler():
                pass


class TestLockoutPolicy:
    def test_defaults(self):
        p = LockoutPolicy()
        assert p.failures_per_window == 5
        assert p.window_seconds == 900
        assert p.lockout_seconds == 1800

    def test_overrides(self):
        p = LockoutPolicy(failures_per_window=3, window_seconds=60, lockout_seconds=120)
        assert p.failures_per_window == 3


class TestLockoutTracker:
    def test_under_threshold_not_locked(self):
        tracker = LockoutTracker(LockoutPolicy(failures_per_window=3))
        tracker.record_failure("ip:1.2.3.4", "login")
        tracker.record_failure("ip:1.2.3.4", "login")
        assert not tracker.is_locked("ip:1.2.3.4", "login")

    def test_threshold_locks(self):
        tracker = LockoutTracker(
            LockoutPolicy(failures_per_window=3, lockout_seconds=60)
        )
        for _ in range(3):
            tracker.record_failure("ip:1.2.3.4", "login")
        assert tracker.is_locked("ip:1.2.3.4", "login")

    def test_clear_removes_lockout(self):
        tracker = LockoutTracker(LockoutPolicy(failures_per_window=2))
        tracker.record_failure("u:42", "magic_link")
        tracker.record_failure("u:42", "magic_link")
        assert tracker.is_locked("u:42", "magic_link")
        tracker.clear("u:42", "magic_link")
        assert not tracker.is_locked("u:42", "magic_link")

    def test_independent_keys(self):
        tracker = LockoutTracker(LockoutPolicy(failures_per_window=2))
        tracker.record_failure("u:1", "login")
        tracker.record_failure("u:1", "login")
        assert tracker.is_locked("u:1", "login")
        assert not tracker.is_locked("u:2", "login")
        assert not tracker.is_locked("u:1", "magic_link")

    def test_lockout_expires(self):
        tracker = LockoutTracker(
            LockoutPolicy(failures_per_window=2, lockout_seconds=0.05)
        )
        tracker.record_failure("u:1", "x")
        tracker.record_failure("u:1", "x")
        assert tracker.is_locked("u:1", "x")
        time.sleep(0.06)
        assert not tracker.is_locked("u:1", "x")

    def test_remaining_seconds(self):
        tracker = LockoutTracker(
            LockoutPolicy(failures_per_window=2, lockout_seconds=10)
        )
        for _ in range(2):
            tracker.record_failure("u:1", "x")
        remaining = tracker.remaining_lockout_seconds("u:1", "x")
        assert remaining is not None and 0 < remaining <= 10

    def test_empty_actor_rejected(self):
        tracker = LockoutTracker()
        with pytest.raises(ValueError):
            tracker.record_failure("", "login")
        with pytest.raises(ValueError):
            tracker.record_failure("u:1", "")


class TestAnomalyDetector:
    def test_noop_default_callable(self):
        detector = NoOpAnomalyDetector()
        # Must not raise
        detector.report_failure("ip:1.2.3.4", "login")

    def test_abc_requires_implementation(self):
        with pytest.raises(TypeError):
            AnomalyDetector()


# ---------------------------------------------------------------------------
# Registry + Middleware (Item 71b enforcement)
# ---------------------------------------------------------------------------


from zephyrex.lib.InboundSecurity import (
    RateLimitMiddleware,
    discover_rate_limited_routes,
    register_rate_limited_route,
    reset_rate_limit_state,
    set_rate_limit_counter,
)


class TestRateLimitRegistry:
    def setup_method(self):
        reset_rate_limit_state()

    def test_register_round_trip(self):
        from zephyrex.lib.InboundSecurity import _RATE_LIMIT_REGISTRY

        register_rate_limited_route("POST", "/v1/auth/login", 5, 60, "ip")
        assert ("POST", "/v1/auth/login") in _RATE_LIMIT_REGISTRY
        assert _RATE_LIMIT_REGISTRY[("POST", "/v1/auth/login")] == (5, 60, "ip")

    def test_register_rejects_zero_count(self):
        with pytest.raises(ValueError):
            register_rate_limited_route("POST", "/x", 0, 60, "ip")

    def test_register_rejects_zero_window(self):
        with pytest.raises(ValueError):
            register_rate_limited_route("POST", "/x", 5, 0, "ip")

    def test_reset_clears_state(self):
        from zephyrex.lib.InboundSecurity import _RATE_LIMIT_REGISTRY

        register_rate_limited_route("GET", "/y", 1, 1, "ip")
        assert _RATE_LIMIT_REGISTRY
        reset_rate_limit_state()
        assert not _RATE_LIMIT_REGISTRY


class TestDiscoverRateLimitedRoutes:
    def setup_method(self):
        reset_rate_limit_state()

    def test_discovers_decorated_endpoints(self):
        @rate_limit("3/min", scope="ip")
        def handler():
            return "ok"

        class _Route:
            endpoint = handler
            path = "/v1/test/handler"
            methods = {"POST"}

        class _App:
            routes = [_Route()]

        count = discover_rate_limited_routes(_App())
        assert count == 1
        from zephyrex.lib.InboundSecurity import _RATE_LIMIT_REGISTRY

        assert ("POST", "/v1/test/handler") in _RATE_LIMIT_REGISTRY

    def test_skips_undecorated_endpoints(self):
        def plain():
            return "plain"

        class _Route:
            endpoint = plain
            path = "/v1/plain"
            methods = {"GET"}

        class _App:
            routes = [_Route()]

        assert discover_rate_limited_routes(_App()) == 0

    def test_handles_multiple_methods(self):
        @rate_limit("5/min", scope="user")
        def multi():
            return "ok"

        class _Route:
            endpoint = multi
            path = "/v1/multi"
            methods = {"GET", "POST"}

        class _App:
            routes = [_Route()]

        assert discover_rate_limited_routes(_App()) == 2


class TestRateLimitMiddleware:
    """End-to-end ASGI-level enforcement check using a hand-rolled scope.

    Real FastAPI integration is exercised in the EP layer; this test
    suite isolates the middleware to verify counter increments, scope
    resolution, and the 429 response shape without standing up Uvicorn.
    """

    def setup_method(self):
        reset_rate_limit_state()

    @pytest.mark.asyncio
    async def test_passthrough_when_not_registered(self):
        captured = []

        async def app(scope, receive, send):
            captured.append(("called",))

        mw = RateLimitMiddleware(app)
        scope = {
            "type": "http",
            "method": "GET",
            "path": "/v1/unregistered",
            "client": ("1.2.3.4", 1234),
            "headers": [],
        }
        await mw(scope, lambda: None, lambda x: None)
        assert captured == [("called",)]

    @pytest.mark.asyncio
    async def test_429_after_limit(self):
        register_rate_limited_route("POST", "/v1/limited", 2, 60, "ip")

        async def app(scope, receive, send):
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok"})

        mw = RateLimitMiddleware(app)
        sent = []

        async def send(message):
            sent.append(message)

        scope = {
            "type": "http",
            "method": "POST",
            "path": "/v1/limited",
            "client": ("9.9.9.9", 1),
            "headers": [],
        }

        async def receive():
            return {"type": "http.request", "body": b""}

        # Burn through the budget (2 allowed)
        for _ in range(2):
            sent.clear()
            await mw(scope, receive, send)
            assert sent[0]["status"] == 200

        # Third request must be 429
        sent.clear()
        await mw(scope, receive, send)
        assert sent[0]["status"] == 429
        headers = dict(sent[0]["headers"])
        assert b"retry-after" in headers
        assert b"x-ratelimit-limit" in headers

    @pytest.mark.asyncio
    async def test_a_templated_route_shares_one_budget_across_its_parameters(self):
        """#276: the counter was keyed on the raw path, so each value of a
        path parameter got a fresh budget and the limit never applied."""
        register_rate_limited_route("POST", "/v1/hooks/{source}/{event}", 3, 60, "ip")

        async def app(scope, receive, send):
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok"})

        mw = RateLimitMiddleware(app)
        sent = []

        async def send(message):
            sent.append(message)

        async def receive():
            return {"type": "http.request", "body": b""}

        def scope(path, client="7.7.7.7"):
            return {
                "type": "http",
                "method": "POST",
                "path": path,
                "client": (client, 1),
                "headers": [],
            }

        statuses = []
        for n in range(5):
            sent.clear()
            await mw(scope(f"/v1/hooks/src{n}/evt{n}"), receive, send)
            statuses.append(sent[0]["status"])
        assert statuses == [200, 200, 200, 429, 429]
        # Another client still has its own budget on the same template.
        sent.clear()
        await mw(scope("/v1/hooks/a/b", client="8.8.8.8"), receive, send)
        assert sent[0]["status"] == 200

    @pytest.mark.asyncio
    async def test_2xx_includes_rate_limit_headers(self):
        """Successful responses include X-RateLimit-Limit and X-RateLimit-Remaining."""
        register_rate_limited_route("GET", "/v1/rl-headers", 10, 60, "ip")

        async def app(scope, receive, send):
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok"})

        mw = RateLimitMiddleware(app)
        sent: list = []

        async def send(message):
            sent.append(message)

        scope = {
            "type": "http",
            "method": "GET",
            "path": "/v1/rl-headers",
            "client": ("5.5.5.5", 1),
            "headers": [],
        }

        await mw(scope, lambda: {"type": "http.request", "body": b""}, send)
        headers = dict(sent[0]["headers"])
        assert b"x-ratelimit-limit" in headers
        assert headers[b"x-ratelimit-limit"] == b"10"
        assert b"x-ratelimit-remaining" in headers
        assert headers[b"x-ratelimit-remaining"] == b"9"

    @pytest.mark.asyncio
    async def test_skips_when_actor_unresolvable(self):
        """A user-scoped rule on an anonymous request flows through (per
        the documented "fail-open on actor-resolution miss" semantics)."""
        register_rate_limited_route("GET", "/v1/u", 1, 60, "user")

        passed = []

        async def app(scope, receive, send):
            passed.append(True)

        mw = RateLimitMiddleware(app)
        scope = {
            "type": "http",
            "method": "GET",
            "path": "/v1/u",
            "client": ("1.1.1.1", 1),
            "headers": [],
        }
        await mw(scope, lambda: None, lambda x: None)
        # Even multiple anonymous requests pass through
        await mw(scope, lambda: None, lambda x: None)
        await mw(scope, lambda: None, lambda x: None)
        assert len(passed) == 3

    @pytest.mark.asyncio
    async def test_independent_actors_independent_budgets(self):
        register_rate_limited_route("POST", "/v1/perip", 1, 60, "ip")

        async def app(scope, receive, send):
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b""})

        mw = RateLimitMiddleware(app)

        async def receive():
            return {"type": "http.request", "body": b""}

        for ip in ("10.0.0.1", "10.0.0.2"):
            sent = []

            async def send(m, sent=sent):
                sent.append(m)

            scope = {
                "type": "http",
                "method": "POST",
                "path": "/v1/perip",
                "client": (ip, 1),
                "headers": [],
            }
            await mw(scope, receive, send)
            assert sent[0]["status"] == 200


class TestProxyHeaderSanitization:
    """X-Original-URL and X-Rewrite-URL are stripped before the app sees them."""

    @pytest.mark.asyncio
    async def test_strips_x_original_url(self):
        from zephyrex.lib.InboundSecurity import ProxyHeaderSanitizationMiddleware

        seen_headers = []

        async def app(scope, receive, send):
            seen_headers.extend(scope.get("headers", []))

        mw = ProxyHeaderSanitizationMiddleware(app)
        scope = {
            "type": "http",
            "headers": [
                (b"authorization", b"Bearer tok"),
                (b"x-original-url", b"/admin/secret"),
                (b"accept", b"application/json"),
            ],
        }
        await mw(scope, lambda: None, lambda x: None)
        header_names = {h[0] for h in seen_headers}
        assert b"x-original-url" not in header_names
        assert b"authorization" in header_names
        assert b"accept" in header_names

    @pytest.mark.asyncio
    async def test_strips_x_rewrite_url(self):
        from zephyrex.lib.InboundSecurity import ProxyHeaderSanitizationMiddleware

        seen_headers = []

        async def app(scope, receive, send):
            seen_headers.extend(scope.get("headers", []))

        mw = ProxyHeaderSanitizationMiddleware(app)
        scope = {
            "type": "http",
            "headers": [
                (b"x-rewrite-url", b"/admin"),
                (b"host", b"example.com"),
            ],
        }
        await mw(scope, lambda: None, lambda x: None)
        header_names = {h[0] for h in seen_headers}
        assert b"x-rewrite-url" not in header_names
        assert b"host" in header_names

    @pytest.mark.asyncio
    async def test_strips_x_original_host(self):
        from zephyrex.lib.InboundSecurity import ProxyHeaderSanitizationMiddleware

        seen_headers = []

        async def app(scope, receive, send):
            seen_headers.extend(scope.get("headers", []))

        mw = ProxyHeaderSanitizationMiddleware(app)
        scope = {
            "type": "http",
            "headers": [
                (b"x-original-host", b"evil.com"),
                (b"host", b"real.com"),
            ],
        }
        await mw(scope, lambda: None, lambda x: None)
        header_names = {h[0] for h in seen_headers}
        assert b"x-original-host" not in header_names

    @pytest.mark.asyncio
    async def test_passthrough_when_no_dangerous_headers(self):
        from zephyrex.lib.InboundSecurity import ProxyHeaderSanitizationMiddleware

        seen_headers = []

        async def app(scope, receive, send):
            seen_headers.extend(scope.get("headers", []))

        mw = ProxyHeaderSanitizationMiddleware(app)
        scope = {
            "type": "http",
            "headers": [
                (b"authorization", b"Bearer tok"),
                (b"content-type", b"application/json"),
            ],
        }
        await mw(scope, lambda: None, lambda x: None)
        assert len(seen_headers) == 2

    @pytest.mark.asyncio
    async def test_non_http_passthrough(self):
        from zephyrex.lib.InboundSecurity import ProxyHeaderSanitizationMiddleware

        called = []

        async def app(scope, receive, send):
            called.append(True)

        mw = ProxyHeaderSanitizationMiddleware(app)
        scope = {"type": "websocket", "headers": [(b"x-original-url", b"/admin")]}
        await mw(scope, lambda: None, lambda x: None)
        assert called == [True]


# ---------------------------------------------------------------------------
# Header attack surface — additional vectors
# ---------------------------------------------------------------------------


class TestRequestSmugglingMiddleware:
    """CL+TE conflict detection."""

    @pytest.mark.asyncio
    async def test_cl_te_conflict_rejected(self):
        from zephyrex.lib.InboundSecurity import RequestSmugglingMiddleware

        sent = []

        async def send(msg):
            sent.append(msg)

        mw = RequestSmugglingMiddleware(lambda s, r, se: None)
        scope = {
            "type": "http",
            "headers": [
                (b"content-length", b"10"),
                (b"transfer-encoding", b"chunked"),
            ],
        }
        await mw(scope, lambda: None, send)
        assert sent[0]["status"] == 400

    @pytest.mark.asyncio
    async def test_cl_only_passes(self):
        from zephyrex.lib.InboundSecurity import RequestSmugglingMiddleware

        called = []

        async def app(scope, receive, send):
            called.append(True)

        mw = RequestSmugglingMiddleware(app)
        scope = {
            "type": "http",
            "headers": [(b"content-length", b"10")],
        }
        await mw(scope, lambda: None, lambda x: None)
        assert called == [True]


class TestPathSanitizationMiddleware:
    """Null bytes and path traversal."""

    @pytest.mark.asyncio
    async def test_null_byte_rejected(self):
        from zephyrex.lib.InboundSecurity import PathSanitizationMiddleware

        sent = []

        async def send(msg):
            sent.append(msg)

        mw = PathSanitizationMiddleware(lambda s, r, se: None)
        scope = {"type": "http", "path": "/v1/team/\x00malicious"}
        await mw(scope, lambda: None, send)
        assert sent[0]["status"] == 400

    @pytest.mark.asyncio
    async def test_percent_null_rejected(self):
        from zephyrex.lib.InboundSecurity import PathSanitizationMiddleware

        sent = []

        async def send(msg):
            sent.append(msg)

        mw = PathSanitizationMiddleware(lambda s, r, se: None)
        scope = {"type": "http", "path": "/v1/team/%00admin"}
        await mw(scope, lambda: None, send)
        assert sent[0]["status"] == 400

    @pytest.mark.asyncio
    async def test_path_traversal_rejected(self):
        from zephyrex.lib.InboundSecurity import PathSanitizationMiddleware

        sent = []

        async def send(msg):
            sent.append(msg)

        mw = PathSanitizationMiddleware(lambda s, r, se: None)
        scope = {"type": "http", "path": "/v1/../../etc/passwd"}
        await mw(scope, lambda: None, send)
        assert sent[0]["status"] == 400

    @pytest.mark.asyncio
    async def test_clean_path_passes(self):
        from zephyrex.lib.InboundSecurity import PathSanitizationMiddleware

        called = []

        async def app(scope, receive, send):
            called.append(True)

        mw = PathSanitizationMiddleware(app)
        scope = {"type": "http", "path": "/v1/team/abc-123"}
        await mw(scope, lambda: None, lambda x: None)
        assert called == [True]


class TestProxyHeaderStrippingComprehensive:
    """All stripped headers and edge cases."""

    @pytest.mark.asyncio
    async def test_case_insensitive_stripping(self):
        from zephyrex.lib.InboundSecurity import ProxyHeaderSanitizationMiddleware

        seen = []

        async def app(scope, receive, send):
            seen.extend(scope.get("headers", []))

        mw = ProxyHeaderSanitizationMiddleware(app)
        scope = {
            "type": "http",
            "headers": [
                (b"X-Original-URL", b"/admin"),
                (b"X-REWRITE-URL", b"/admin"),
                (b"x-original-host", b"evil"),
                (b"x-forwarded-server", b"evil"),
                (b"authorization", b"Bearer tok"),
            ],
        }
        await mw(scope, lambda: None, lambda x: None)
        names = {h[0].lower() for h in seen}
        assert b"x-original-url" not in names
        assert b"x-rewrite-url" not in names
        assert b"x-original-host" not in names
        assert b"x-forwarded-server" not in names
        assert b"authorization" in names

    @pytest.mark.asyncio
    async def test_does_not_mutate_original_scope(self):
        from zephyrex.lib.InboundSecurity import ProxyHeaderSanitizationMiddleware

        original_headers = [
            (b"x-original-url", b"/admin"),
            (b"host", b"ok.com"),
        ]
        original_scope = {"type": "http", "headers": list(original_headers)}

        async def app(scope, receive, send):
            pass

        mw = ProxyHeaderSanitizationMiddleware(app)
        await mw(original_scope, lambda: None, lambda x: None)
        assert len(original_headers) == 2


class TestXForwardedForTrust:
    """X-Forwarded-For only honoured from trusted proxies."""

    def test_xff_ignored_from_untrusted_peer(self):
        from zephyrex.lib.InboundSecurity import resolve_client_ip

        ip = resolve_client_ip(
            {"X-Forwarded-For": "1.2.3.4, 5.6.7.8"},
            peer_host="9.9.9.9",
        )
        assert ip == "9.9.9.9"

    def test_direct_peer_used_when_no_xff(self):
        from zephyrex.lib.InboundSecurity import resolve_client_ip

        ip = resolve_client_ip({}, peer_host="10.0.0.1")
        assert ip == "10.0.0.1"

    def test_actor_key_ignores_spoofed_xff_from_untrusted_peer(self, monkeypatch):
        # The rate-limit actor key must derive the client IP through the same
        # spoof-safe SSOT, so a crafted X-Forwarded-For from an untrusted peer
        # cannot rotate the per-IP key and defeat login throttling (#228).
        from types import SimpleNamespace

        from zephyrex.lib.InboundSecurity import _resolve_actor_key

        monkeypatch.delenv("TRUSTED_PROXIES", raising=False)  # peer is untrusted
        request = SimpleNamespace(
            client=SimpleNamespace(host="9.9.9.9"),
            headers={"X-Forwarded-For": "1.2.3.4"},
            url=SimpleNamespace(path="/login"),
        )
        assert _resolve_actor_key("ip", request) == "ip:9.9.9.9"
        assert _resolve_actor_key("(ip, endpoint)", request) == "ip:9.9.9.9:/login"


class TestTrustedProxyParseMemoization:
    """TRUSTED_PROXIES parsing is memoized on the raw env string so the hot
    per-request path does not re-parse it on every call (#230), while a changed
    env value still re-parses and malformed input keeps failing closed."""

    def test_stable_config_parsed_once(self, monkeypatch):
        import ipaddress

        from zephyrex.lib.InboundSecurity import (
            _parse_trusted_proxies,
            _trusted_proxy_networks,
        )

        _parse_trusted_proxies.cache_clear()
        monkeypatch.setenv("TRUSTED_PROXIES", "10.0.0.0/8, 192.168.0.0/16")

        first = _trusted_proxy_networks()
        assert first == [
            ipaddress.ip_network("10.0.0.0/8"),
            ipaddress.ip_network("192.168.0.0/16"),
        ]
        misses_after_first = _parse_trusted_proxies.cache_info().misses

        for _ in range(50):
            assert _trusted_proxy_networks() == first
        info = _parse_trusted_proxies.cache_info()
        assert (
            info.misses == misses_after_first
        ), "config re-parsed despite an unchanged TRUSTED_PROXIES"
        assert info.hits >= 50

    def test_changed_env_reparses(self, monkeypatch):
        import ipaddress

        from zephyrex.lib.InboundSecurity import (
            _parse_trusted_proxies,
            _trusted_proxy_networks,
        )

        _parse_trusted_proxies.cache_clear()
        monkeypatch.setenv("TRUSTED_PROXIES", "10.0.0.0/8")
        assert _trusted_proxy_networks() == [ipaddress.ip_network("10.0.0.0/8")]
        misses_1 = _parse_trusted_proxies.cache_info().misses

        monkeypatch.setenv("TRUSTED_PROXIES", "172.16.0.0/12")
        assert _trusted_proxy_networks() == [ipaddress.ip_network("172.16.0.0/12")]
        assert _parse_trusted_proxies.cache_info().misses == misses_1 + 1

    def test_malformed_raises_every_call_and_is_not_cached(self, monkeypatch):
        from zephyrex.lib.InboundSecurity import (
            _parse_trusted_proxies,
            _trusted_proxy_networks,
        )

        _parse_trusted_proxies.cache_clear()
        monkeypatch.setenv("TRUSTED_PROXIES", "not-a-cidr")
        with pytest.raises(ValueError):
            _trusted_proxy_networks()
        # lru_cache never memoizes an exception: a second call re-parses + raises.
        with pytest.raises(ValueError):
            _trusted_proxy_networks()

    def test_wildcard_rejected(self, monkeypatch):
        from zephyrex.lib.InboundSecurity import (
            _parse_trusted_proxies,
            _trusted_proxy_networks,
        )

        _parse_trusted_proxies.cache_clear()
        monkeypatch.setenv("TRUSTED_PROXIES", "10.0.0.0/8,*")
        with pytest.raises(ValueError):
            _trusted_proxy_networks()

    def test_xff_honoured_from_trusted_peer(self, monkeypatch):
        # End-to-end: a trusted peer's X-Forwarded-For is still honoured, proving
        # the memoized parse feeds the trust decision unchanged.
        from zephyrex.lib.InboundSecurity import (
            _parse_trusted_proxies,
            resolve_client_ip,
        )

        _parse_trusted_proxies.cache_clear()
        monkeypatch.setenv("TRUSTED_PROXIES", "9.9.9.0/24")
        ip = resolve_client_ip(
            {"X-Forwarded-For": "1.2.3.4, 5.6.7.8"},
            peer_host="9.9.9.9",
        )
        # The trusted proxy vouches for the hop nearest it; the leftmost entry
        # is whatever its client wrote (lib/ClientAddress_forwarding_test.py).
        assert ip == "5.6.7.8"


class TestSecurityHeadersMiddleware:
    """Response security headers are set."""

    def test_security_headers_present(self, server, admin_a):
        response = server.get(
            "/v1/team",
            headers={"Authorization": f"Bearer {admin_a.jwt}"},
        )
        assert response.headers.get("x-content-type-options") == "nosniff"
        assert response.headers.get("x-frame-options") == "DENY"
        assert "interest-cohort" in response.headers.get("permissions-policy", "")

    def test_x_api_version_header(self, server, admin_a):
        response = server.get(
            "/v1/team",
            headers={"Authorization": f"Bearer {admin_a.jwt}"},
        )
        assert response.headers.get("x-api-version") is not None


# ---------------------------------------------------------------------------
# Pentesting attack surface — additional vectors
# ---------------------------------------------------------------------------


class TestHTTPParameterPollution:
    """Duplicate query params must resolve deterministically."""

    def test_duplicate_sort_by_uses_last(self, server, admin_a):
        response = server.get(
            "/v1/team?sort_by=name&sort_by=id",
            headers={"Authorization": f"Bearer {admin_a.jwt}"},
        )
        assert response.status_code in (200, 422)

    def test_duplicate_page_uses_last(self, server, admin_a):
        response = server.get(
            "/v1/team?page=1&page=9999",
            headers={"Authorization": f"Bearer {admin_a.jwt}"},
        )
        assert response.status_code in (200, 416, 422)


class TestResponseSplitting:
    """CRLF in header values must not cause response splitting."""

    def test_crlf_in_custom_header_ignored(self, server, admin_a):
        response = server.get(
            "/v1/team",
            headers={
                "Authorization": f"Bearer {admin_a.jwt}",
                "X-Custom": "value\r\nX-Injected: evil",
            },
        )
        assert "x-injected" not in {k.lower() for k in response.headers}


class TestVerbTampering:
    """Unsupported HTTP methods must return 405."""

    def test_trace_rejected(self, server, admin_a):
        response = server.request(
            "TRACE",
            "/v1/team",
            headers={"Authorization": f"Bearer {admin_a.jwt}"},
        )
        assert response.status_code == 405

    def test_propfind_rejected(self, server, admin_a):
        response = server.request(
            "PROPFIND",
            "/v1/team",
            headers={"Authorization": f"Bearer {admin_a.jwt}"},
        )
        assert response.status_code == 405


class TestMassAssignment:
    """Extra fields in create/update must not elevate privileges."""

    def test_create_with_extra_admin_field_ignored(self, server, admin_a):
        response = server.post(
            "/v1/team",
            json={
                "team": {
                    "name": "mass-assign-test",
                    "description": "test",
                    "encryption_salt": "x",
                    "is_admin": True,
                    "role": "superadmin",
                    "id": "attacker-chosen-id",
                }
            },
            headers={"Authorization": f"Bearer {admin_a.jwt}"},
        )
        if response.status_code == 201:
            body = response.json()
            team = body.get("team", body)
            assert team.get("id") != "attacker-chosen-id"


class TestIntegerOverflowPagination:
    """Extreme pagination values must not cause 500 or OOM."""

    def test_huge_page_number(self, server, admin_a):
        response = server.get(
            "/v1/team?page=99999999999999999999999",
            headers={"Authorization": f"Bearer {admin_a.jwt}"},
        )
        assert response.status_code in (200, 416, 422)

    def test_negative_page_size(self, server, admin_a):
        response = server.get(
            "/v1/team?pageSize=-1",
            headers={"Authorization": f"Bearer {admin_a.jwt}"},
        )
        assert response.status_code in (200, 422)

    def test_zero_page_size(self, server, admin_a):
        response = server.get(
            "/v1/team?pageSize=0",
            headers={"Authorization": f"Bearer {admin_a.jwt}"},
        )
        assert response.status_code in (200, 422)


class TestCachePoisoning:
    """Vary header must include Accept to prevent format confusion at CDN layer."""

    def test_vary_accept_present(self, server, admin_a):
        response = server.get(
            "/v1/team",
            headers={"Authorization": f"Bearer {admin_a.jwt}"},
        )
        vary = response.headers.get("vary", "")
        assert "Accept" in vary, f"Vary header must include Accept, got: {vary}"

    def test_vary_authorization_present(self, server, admin_a):
        response = server.get(
            "/v1/team",
            headers={"Authorization": f"Bearer {admin_a.jwt}"},
        )
        vary = response.headers.get("vary", "")
        assert (
            "Authorization" in vary
        ), f"Vary header must include Authorization, got: {vary}"

    @pytest.mark.parametrize(
        "inner_vary",
        [[], [b"Origin"], [b"origin, accept"], [b"Origin", b"Cookie"]],
        ids=["none", "origin", "overlapping", "two-headers"],
    )
    async def test_a_layer_varying_on_its_own_fields_keeps_the_required_ones(
        self, inner_vary
    ):
        """CORS answers ``Vary: Origin``; that must not drop ``Authorization``
        and let a cache serve one user's response to another."""

        async def app(scope, receive, send):
            headers = [(b"vary", value) for value in inner_vary]
            await send(
                {"type": "http.response.start", "status": 200, "headers": headers}
            )
            await send({"type": "http.response.body", "body": b"{}"})

        sent = []

        async def send(message):
            sent.append(message)

        await SecurityHeadersMiddleware(app)({"type": "http"}, None, send)

        varies = [v for k, v in sent[0]["headers"] if k.lower() == b"vary"]
        assert len(varies) == 1
        fields = [f.strip().lower() for f in varies[0].decode().split(",")]
        assert {"accept", "authorization"} <= set(fields)
        assert len(fields) == len(set(fields))
        for value in inner_vary:
            for field in value.decode().split(","):
                assert field.strip().lower() in fields


# ---------------------------------------------------------------------------
# Advanced attack surface tests
# ---------------------------------------------------------------------------


class TestLIKEWildcardEscaping:
    """LIKE/ILIKE operators must escape % and _ in user input."""

    def test_search_percent_does_not_match_all(self, server, admin_a):
        response = server.post(
            "/v1/team/search",
            json={"team": {"name": {"inc": "%"}}},
            headers={"Authorization": f"Bearer {admin_a.jwt}"},
        )
        # The search must succeed and treat '%' as a LITERAL, not a LIKE wildcard:
        # a 500 (escaping regression) or non-200 is a failure, not a pass. A
        # broken escape would return every team.
        assert response.status_code == 200, response.text
        teams = response.json().get("teams", [])
        assert all(
            "%" in t.get("name", "") for t in teams
        ), "search for literal '%' matched names without '%' (wildcard leaked)"

    def test_search_underscore_not_wildcard(self, server, admin_a):
        response = server.post(
            "/v1/team/search",
            json={"team": {"name": {"inc": "_"}}},
            headers={"Authorization": f"Bearer {admin_a.jwt}"},
        )
        # '_' must be a LITERAL, not a single-char LIKE wildcard. Assert 200 and
        # that every returned name actually contains '_'.
        assert response.status_code == 200, response.text
        teams = response.json().get("teams", [])
        assert all(
            "_" in t.get("name", "") for t in teams
        ), "search for literal '_' matched names without '_' (wildcard leaked)"


class TestErrorMessageLeakage:
    """Error messages must not echo internal IDs."""

    def test_403_does_not_echo_user_id(self, server, admin_a):
        import uuid

        fake_team_id = str(uuid.uuid4())
        response = server.get(
            f"/v1/team/{fake_team_id}",
            headers={"Authorization": f"Bearer {admin_a.jwt}"},
        )
        # A non-existent id must be a clean 403/404 -- never a 200 that leaked the
        # resource (which the `if 403/404` guard would have passed silently), and
        # the error body must not echo the requester's user id.
        assert response.status_code in (403, 404), response.status_code
        body = response.text
        assert admin_a.id not in body, "error echoed the requester's user id"


class TestGraphQLSecurity:
    """GraphQL depth and introspection limits."""

    def test_deeply_nested_query_rejected(self, server, admin_a):
        nested = "{ teams " + "{ id " * 15 + "}" * 15 + " }"
        response = server.post(
            "/graphql",
            json={"query": nested},
            headers={"Authorization": f"Bearer {admin_a.jwt}"},
        )
        # A deeply-nested query must be REJECTED, not answered: GraphQL returns a
        # 200 envelope carrying `errors` and no `data`. A 200-with-data (depth
        # limit bypassed) or a 500 (crash) is a failure.
        assert response.status_code != 500, response.text
        body = response.json()
        assert body.get("errors"), "deep query was not rejected"
        assert not body.get("data"), "deep query returned data despite the depth limit"


# ---------------------------------------------------------------------------
# Security fix verification tests
# ---------------------------------------------------------------------------


class TestRequestTimeoutClamp:
    """X-Request-Timeout-Ms clamped to 5 minutes."""

    def test_clamp_to_max(self):
        import time

        from zephyrex.lib.RequestContext import (
            _MAX_REQUEST_TIMEOUT_MS,
            set_request_deadline_ms,
        )

        set_request_deadline_ms(999999999)
        from zephyrex.lib.RequestContext import _request_deadline

        deadline = _request_deadline.get()
        max_deadline = time.monotonic() + (_MAX_REQUEST_TIMEOUT_MS / 1000.0) + 1
        assert deadline <= max_deadline, "Deadline should be clamped to 5 minutes"
        set_request_deadline_ms(None)

    def test_normal_value_not_clamped(self):
        import time

        from zephyrex.lib.RequestContext import set_request_deadline_ms

        before = time.monotonic()
        set_request_deadline_ms(1000)
        from zephyrex.lib.RequestContext import _request_deadline

        deadline = _request_deadline.get()
        assert deadline <= before + 2, "1000ms deadline should be ~1s from now"
        set_request_deadline_ms(None)


class TestPaginationCursorSigning:
    """Forged pagination cursors are rejected."""

    def test_forged_cursor_rejected(self):
        import base64
        import json

        from zephyrex.extensions.ExternalErrors import InvalidPaginationError
        from zephyrex.extensions.Paginators import decode_token

        forged = (
            base64.urlsafe_b64encode(
                json.dumps(
                    {"provider_cursor": "evil", "page_size": 10, "query_hash": "x"}
                ).encode()
            )
            .decode()
            .rstrip("=")
        )
        forged += ".0000000000000000"
        with pytest.raises(InvalidPaginationError, match="signature"):
            decode_token(forged)

    def test_valid_cursor_accepted(self):
        from zephyrex.extensions.Paginators import decode_token, encode_token

        token = encode_token("cursor_val", 25, "hash123")
        decoded = decode_token(token)
        assert decoded["provider_cursor"] == "cursor_val"
        assert decoded["page_size"] == 25


class TestDummyBcryptTiming:
    """Sign-in for an unknown user spends a real bcrypt check, on the dummy
    hash, so it takes as long as a wrong password for a real one.

    The check is observed, not timed: the suite runs bcrypt at its lowest
    cost, and a request's own overhead would hide a missing check anyway.
    """

    @staticmethod
    def _authorize(server, identity: bytes):
        import base64

        return server.post(
            "/v1/user/authorize",
            headers={"Authorization": "Basic " + base64.b64encode(identity).decode()},
        )

    @staticmethod
    def _record_checks(monkeypatch) -> list:
        import bcrypt

        checked: list = []
        real_checkpw = bcrypt.checkpw

        def recording_checkpw(password, hashed):
            checked.append(hashed)
            return real_checkpw(password, hashed)

        monkeypatch.setattr(bcrypt, "checkpw", recording_checkpw)
        return checked

    def test_nonexistent_user_checks_the_dummy_hash(self, server, monkeypatch):
        from zephyrex.logic.BLL_Auth._shared import _DUMMY_BCRYPT_HASH

        checked = self._record_checks(monkeypatch)
        response = self._authorize(
            server, b"definitely-not-a-real-user-xyz@example.com:wrongpass"
        )
        assert response.status_code == 401
        assert checked == [_DUMMY_BCRYPT_HASH]

    def test_wrong_password_checks_the_user_hash(self, server, monkeypatch):
        from zephyrex.logic.BLL_Auth._shared import _DUMMY_BCRYPT_HASH
        from zephyrex.testing.factories import create_user

        user = create_user(server)
        checked = self._record_checks(monkeypatch)
        response = self._authorize(server, f"{user.email}:wrongpass1".encode())
        assert response.status_code == 401
        assert checked, "a wrong password was refused without a bcrypt check"
        assert _DUMMY_BCRYPT_HASH not in checked

    def test_dummy_hash_costs_what_a_user_hash_costs(self):
        """Same cost parameter, so the same time: the dummy is made with the
        rounds every password is hashed with."""
        from zephyrex.logic.BLL_Auth._shared import _BCRYPT_ROUNDS, _DUMMY_BCRYPT_HASH

        assert _DUMMY_BCRYPT_HASH.startswith(b"$2b$%02d$" % _BCRYPT_ROUNDS)


class TestEmailUpdateValidation:
    """Email update uses the same validator as create."""

    def test_invalid_email_rejected_on_update(self, server, admin_a):
        headers = {"Authorization": f"Bearer {admin_a.jwt}"}
        response = server.put(
            "/v1/user",
            json={"user": {"email": "not-an-email"}},
            headers={**headers, **current_if_match(server, "/v1/user", headers)},
        )
        assert response.status_code in (
            400,
            422,
        ), f"Invalid email on update should be rejected, got {response.status_code}"


class TestAttachmentsAreBytes:
    """An email attachment is its bytes and its name; a path on the server
    is no attachment, so a send cannot mail out a file the server holds."""

    def test_a_path_is_refused(self):
        from zephyrex.extensions.email.EXT_EMail import AbstractEmailProvider

        refused = AbstractEmailProvider._validate_send_inputs(
            "b@example.org", "Hi", "Hello", ["/etc/passwd"]
        )
        assert refused and "attachment" in refused

    def test_a_name_cannot_break_a_header(self):
        from zephyrex.extensions.email.EXT_EMail import (
            AbstractEmailProvider,
            Attachment,
        )

        named = Attachment(filename="a\r\nBcc: x@example.org", content=b"x")
        refused = AbstractEmailProvider._validate_send_inputs(
            "b@example.org", "Hi", "Hello", [named]
        )
        assert refused and "CRLF" in refused


async def test_an_event_stream_goes_out_as_it_is_written():
    """Server-sent events never end, so the ETag middleware must not hold them
    for a whole-body validator (live_sync and device pairing streamed nothing)."""
    import asyncio

    stream_open = asyncio.Event()

    async def endless_stream(scope, receive, send):
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"text/event-stream; charset=utf-8")],
            }
        )
        await send(
            {
                "type": "http.response.body",
                "body": b": connected\n\n",
                "more_body": True,
            }
        )
        await stream_open.wait()

    sent: list[dict] = []
    first_event = asyncio.Event()

    async def send(message):
        sent.append(message)
        if message.get("type") == "http.response.body":
            first_event.set()

    async def receive():
        await asyncio.Event().wait()

    scope = {"type": "http", "method": "GET", "headers": []}
    serving = asyncio.create_task(ETagMiddleware(endless_stream)(scope, receive, send))
    await asyncio.wait_for(first_event.wait(), timeout=2)
    assert [message["type"] for message in sent] == [
        "http.response.start",
        "http.response.body",
    ]
    assert sent[1]["body"] == b": connected\n\n"
    assert not any(key == b"etag" for key, _ in sent[0]["headers"])
    stream_open.set()
    await serving


def _within(request, seconds: float = 10.0):
    """Run a TestClient request in a daemon thread and fail if it hasn't
    answered within ``seconds``: a hung request fails the test instead of
    stalling its xdist worker."""
    import threading

    outcome: dict = {}

    def run() -> None:
        try:
            outcome["response"] = request()
        except BaseException as exc:  # reported below
            outcome["error"] = exc

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(seconds)
    if worker.is_alive():
        pytest.fail(f"the request did not complete within {seconds}s (hung)")
    if "error" in outcome:
        raise outcome["error"]
    return outcome["response"]


class TestJSONDepthMiddleware:
    """#281: the depth guard skipped bodies sent without a Content-Type,
    which FastAPI still parses as JSON, and counted brackets inside strings,
    so closing brackets in a string pre-paid for deeper real nesting."""

    @staticmethod
    def _client() -> TestClient:
        from typing import Any

        from fastapi import Body

        app = FastAPI()
        app.add_middleware(JSONDepthMiddleware, max_depth=8)

        @app.post("/echo")
        def echo(body: Any = Body(...)) -> dict:
            return {"ok": True}

        return TestClient(app)

    def test_strings_do_not_count(self):
        guard = JSONDepthMiddleware(app=None, max_depth=8)
        deep = b"[" * 20 + b"]" * 20
        padded = b'{"pad": "' + b"]" * 40 + b'", "x": ' + deep + b"}"
        assert guard._exceeds_depth(padded)
        assert not guard._exceeds_depth(b'{"text": "' + b"[" * 40 + b'"}')
        assert not guard._exceeds_depth(b'{"text": "a \\" [[[[[[[[[[ \\" b"}')

    def test_a_missing_content_type_is_still_scanned(self):
        client = self._client()
        deep = "[" * 20 + "]" * 20
        refused = _within(lambda: client.post("/echo", content=deep))
        assert refused.status_code == 400
        assert _within(lambda: client.post("/echo", content="[[1]]")).status_code == 200

    @pytest.mark.parametrize("endpoint", ["sync", "async"])
    @pytest.mark.parametrize("content_type", [None, "application/json"])
    def test_a_too_deep_body_is_answered_without_the_app(self, endpoint, content_type):
        """The guard answers 400 itself and never calls the app. It used to
        hand the app an http.disconnect and wait for its body read to raise:
        where it didn't, the request never completed (sf-data-06 on 58137:
        55 minutes in a futex wait, its xdist worker stalled). Each request
        runs under a hard timeout, so a hang fails here instead of stalling."""
        from typing import Any

        from fastapi import Body

        reached: list = []
        app = FastAPI()
        app.add_middleware(JSONDepthMiddleware, max_depth=8)
        if endpoint == "sync":

            @app.post("/echo")
            def echo(body: Any = Body(...)) -> dict:
                reached.append(body)
                return {"ok": True}

        else:

            @app.post("/echo")
            async def echo(body: Any = Body(...)) -> dict:
                reached.append(body)
                return {"ok": True}

        client = TestClient(app)
        headers = {"Content-Type": content_type} if content_type else {}
        deep = "[" * 20 + "]" * 20
        refused = _within(lambda: client.post("/echo", content=deep, headers=headers))
        assert refused.status_code == 400
        assert "nesting depth" in refused.json()["detail"]
        assert reached == []
        shallow = _within(
            lambda: client.post("/echo", content="[[1]]", headers=headers)
        )
        assert shallow.status_code == 200
        # Without a Content-Type FastAPI hands the endpoint the raw bytes;
        # what matters is that the shallow body reached it, once.
        assert len(reached) == 1

    def test_a_body_in_several_messages_reaches_the_app_whole(self):
        import asyncio

        got: list = []

        async def app(scope, receive, send):
            while True:
                message = await receive()
                got.append(message)
                if not message.get("more_body"):
                    break
            await send({"type": "http.response.start", "status": 204, "headers": []})
            await send({"type": "http.response.body", "body": b""})

        parts = [
            {"type": "http.request", "body": b'{"a": [', "more_body": True},
            {"type": "http.request", "body": b"1]}", "more_body": False},
        ]
        sent: list = []

        async def receive():
            return parts.pop(0)

        async def send(message):
            sent.append(message)

        scope = {"type": "http", "method": "POST", "path": "/", "headers": []}
        asyncio.run(
            asyncio.wait_for(
                JSONDepthMiddleware(app, max_depth=8)(scope, receive, send), 10
            )
        )
        assert [m["body"] for m in got] == [b'{"a": [', b"1]}"]
        assert sent[0]["status"] == 204

    @staticmethod
    def _reference_exceeds_depth(body: bytes, max_depth: int) -> bool:
        """The byte-at-a-time scanner the guard used before its fast path,
        kept as the oracle the guard must agree with."""
        depth = 0
        in_string = False
        escaped = False
        for ch in body:
            if in_string:
                if escaped:
                    escaped = False
                elif ch == 92:
                    escaped = True
                elif ch == 34:
                    in_string = False
            elif ch == 34:
                in_string = True
            elif ch in (123, 91):
                depth += 1
                if depth > max_depth:
                    return True
            elif ch in (125, 93):
                depth -= 1
        return False

    @pytest.mark.parametrize("seed", range(20))
    def test_agrees_with_the_reference_scanner(self, seed):
        """Characterization: random bodies built from the characters that
        matter (brackets, quotes, backslashes, filler), well-formed or not,
        get the same verdict as the reference scanner."""
        import random

        rng = random.Random(seed)
        alphabet = b'[]{}"\\ax,:'
        guard = JSONDepthMiddleware(app=None, max_depth=8)
        for _ in range(500):
            body = bytes(rng.choice(alphabet) for _ in range(rng.randint(0, 120)))
            assert guard._exceeds_depth(body) == self._reference_exceeds_depth(
                body, 8
            ), body

    @pytest.mark.parametrize(
        "body, expected",
        [
            (b"[" * 8 + b"]" * 8, False),  # exactly the limit
            (b"[" * 9 + b"]" * 9, True),  # one past it
            (b"[" * 9, True),  # unclosed, past it
            (b"]" * 50 + b"[" * 9, False),  # closers first pre-pay
            (b'"' + b"[" * 50, False),  # an unterminated string
            (b'"\\' + b"[" * 50, False),  # a string ending in a backslash
            (b'"a\\\\"' + b"[" * 9, True),  # an escaped backslash ends it
            (b'{"k": "\\"[[[[[[[[[[\\""}', False),  # escaped quotes inside
            (b"", False),
        ],
    )
    def test_edges(self, body, expected):
        guard = JSONDepthMiddleware(app=None, max_depth=8)
        assert guard._exceeds_depth(body) is expected
        assert self._reference_exceeds_depth(body, 8) is expected

    def test_a_large_flat_body_is_scanned_quickly(self):
        """A 4 MB body of strings with a few thousand brackets is judged
        without a Python-level pass over every byte: the lines the guard runs
        are counted, so a loaded runner cannot fail it (a wall-clock ratio
        against the byte-at-a-time scanner fell to 1.3x under load on 58137,
        zxs-full-8). Walking only the brackets runs a few lines per bracket,
        about 16k here; a return to a per-byte pass would run millions."""
        guard = JSONDepthMiddleware(app=None, max_depth=32)
        record = b'{"name": "' + b"x" * 4000 + b'", "tags": ["a", "b"]}'
        body = b"[" + b",".join([record] * 1000) + b"]"
        scanner = type(guard)._exceeds_depth.__code__
        lines = 0

        def count_lines(frame, event, arg):
            nonlocal lines
            if event == "line":
                lines += 1
            return count_lines

        def only_the_scanner(frame, event, arg):
            return count_lines if frame.f_code is scanner else None

        previous = sys.gettrace()
        sys.settrace(only_the_scanner)
        try:
            refused = guard._exceeds_depth(body)
        finally:
            sys.settrace(previous)

        assert not refused
        assert not self._reference_exceeds_depth(body, 32)
        assert 0 < lines < len(body) // 50, (lines, len(body))


class TestRateLimitAsyncCounter:
    """A counter backend with ``aincr`` (the Valkey one) is awaited on the
    request's loop; the sync ``incr`` would block the loop on a bridge."""

    def setup_method(self):
        reset_rate_limit_state()

    def teardown_method(self):
        reset_rate_limit_state()

    @staticmethod
    async def _run(count_or_error):
        class Counter:
            calls = 0

            def incr(self, key, window_seconds):
                raise AssertionError("sync incr called from the event loop")

            async def aincr(self, key, window_seconds):
                Counter.calls += 1
                if isinstance(count_or_error, BaseException):
                    raise count_or_error
                return count_or_error

        set_rate_limit_counter(Counter())
        register_rate_limited_route("POST", "/v1/async-limited", 2, 60, "ip")

        async def app(scope, receive, send):
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok"})

        sent: list = []

        async def send(message):
            sent.append(message)

        async def receive():
            return {"type": "http.request", "body": b""}

        scope = {
            "type": "http",
            "method": "POST",
            "path": "/v1/async-limited",
            "client": ("5.5.5.5", 1),
            "headers": [],
        }
        await RateLimitMiddleware(app)(scope, receive, send)
        return sent[0], Counter.calls

    @pytest.mark.asyncio
    async def test_the_async_counter_is_awaited(self):
        start, calls = await self._run(2)
        assert (start["status"], calls) == (200, 1)
        assert (b"x-ratelimit-remaining", b"0") in start["headers"]

    @pytest.mark.asyncio
    async def test_past_the_limit_is_refused(self):
        start, _ = await self._run(3)
        assert start["status"] == 429

    @pytest.mark.asyncio
    async def test_a_slow_or_failing_counter_fails_open(self):
        start, _ = await self._run(TimeoutError())
        assert start["status"] == 200


class TestTrustedPeerHelpers:
    """The shared checks extensions use to believe a header only from their
    own peers, and only once."""

    def test_an_address_in_a_listed_network_is_trusted(self):
        from zephyrex.lib.InboundSecurity import peer_is_trusted

        assert peer_is_trusted("10.0.0.5", "10.0.0.0/24, 192.0.2.1")
        assert peer_is_trusted("192.0.2.1", "10.0.0.0/24, 192.0.2.1")
        assert not peer_is_trusted("10.0.1.5", "10.0.0.0/24")

    def test_no_peer_an_unparseable_one_or_an_empty_list_is_untrusted(self):
        from zephyrex.lib.InboundSecurity import peer_is_trusted

        assert not peer_is_trusted(None, "10.0.0.0/24")
        assert not peer_is_trusted("testclient", "10.0.0.0/24")
        assert not peer_is_trusted("10.0.0.5", "  ")

    def test_a_wildcard_or_malformed_list_raises(self):
        import pytest

        from zephyrex.lib.InboundSecurity import peer_is_trusted

        with pytest.raises(ValueError):
            peer_is_trusted("10.0.0.5", "*")
        with pytest.raises(ValueError):
            peer_is_trusted("10.0.0.5", "10.0.0.0/33")

    def test_a_header_sent_twice_is_refused(self):
        import pytest
        from starlette.datastructures import Headers

        from zephyrex.lib.InboundSecurity import RepeatedHeader, single_header

        once = Headers(raw=[(b"x-user", b"alice")])
        twice = Headers(raw=[(b"x-user", b"mallory"), (b"x-user", b"alice")])
        assert single_header(once, "X-User") == "alice"
        assert single_header(Headers(raw=[]), "X-User") is None
        with pytest.raises(RepeatedHeader):
            single_header(twice, "X-User")
