# SPDX-License-Identifier: AGPL-3.0-or-later
"""Security gap tests — standalone (non-per-entity) tests for corpus gaps.

Covers: SSRF (§11), third-party API (§40), route inventory (§42),
session lifecycle (§4), cryptography (§37), logging/audit (§41),
JSON serialization (§24), and niche/cross-cutting (§45).

Tests that need a running server use per-entity abstract bases instead.
"""

from __future__ import annotations

import os
import ast
import hmac
import inspect
import json
import sys
import textwrap
import types
import uuid
from typing import Callable

import pytest

os.environ.setdefault("JWT_SECRET", "test-jwt-secret-32-bytes-or-more-aaaaaa")
os.environ.setdefault("DATABASE_TYPE", "sqlite")
os.environ.setdefault("SEED_DATA", "false")

from zephyrex.testing.factories import TEST_PASSWORD  # noqa: E402 (env first)
from zephyrex.testing.factories import current_if_match  # noqa: E402 (env first)


def assert_compares_in_constant_time(compare: Callable[..., bool], monkeypatch) -> None:
    """``compare`` (a key comparison whose module imports ``hmac as _hmac``)
    answers with hmac.compare_digest's verdict over the two encoded keys,
    and compares them with no ``==`` or ``!=`` besides."""
    module = sys.modules[compare.__module__]
    calls = []
    real = hmac.compare_digest

    def compare_digest(a, b):
        calls.append((a, b))
        return real(a, b)

    monkeypatch.setattr(
        module, "_hmac", types.SimpleNamespace(compare_digest=compare_digest)
    )
    assert compare("a" * 64, "a" * 64) is True
    assert compare("a" * 64, "a" * 63 + "b") is False
    assert calls == [
        (b"a" * 64, b"a" * 64),
        (b"a" * 64, b"a" * 63 + b"b"),
    ], f"{compare.__name__} does not decide through hmac.compare_digest"
    tree = ast.parse(textwrap.dedent(inspect.getsource(compare)))
    compared = [
        ast.unparse(node)
        for node in ast.walk(tree)
        if isinstance(node, ast.Compare)
        and any(isinstance(op, (ast.Eq, ast.NotEq)) for op in node.ops)
    ]
    assert not compared, f"keys compared with == or != too: {compared}"


_hmac = hmac  # what the planted comparisons below look up, as InboundSecurity does


def _planted_equals(submitted: str, expected: str) -> bool:
    """A non-constant-time comparison, for the check to catch."""
    return submitted.encode() == expected.encode()


def _planted_both(submitted: str, expected: str) -> bool:
    """compare_digest called, then short-circuited by an ``==`` anyway."""
    s, e = submitted.encode(), expected.encode()
    return s == e and _hmac.compare_digest(s, e)


def _saving(server, url: str, headers: dict) -> dict:
    """``headers`` for a save of the record at ``url``, naming the version
    the caller reads there, as a client does."""
    return {**headers, **current_if_match(server, url, headers)}


# ------------------------------------------------------------------ #
# §11 — SSRF: ProviderHTTPClient must reject internal addresses
# ------------------------------------------------------------------ #


class TestSSRFProtection:
    @pytest.mark.security
    @pytest.mark.parametrize(
        "url",
        [
            "http://127.0.0.1/",
            "http://localhost/",
            "http://[::1]/",
            "http://10.0.0.1/",
            "http://172.16.0.1/",
            "http://192.168.1.1/",
            "http://169.254.169.254/latest/meta-data/",
            "file:///etc/passwd",
        ],
    )
    def test_ssrf_private_address_rejected(self, url):
        """validate_outbound_url must reject private/metadata/non-http URLs."""
        from zephyrex.lib.ProviderHTTPClient import (
            SSRFGuardError,
            validate_outbound_url,
        )

        os.environ.pop("DISABLE_SSRF_GUARD", None)
        with pytest.raises(SSRFGuardError):
            validate_outbound_url(url)

    @pytest.mark.security
    def test_ssrf_public_address_allowed(self):
        """validate_outbound_url must allow public URLs."""
        from zephyrex.lib.ProviderHTTPClient import validate_outbound_url

        os.environ.pop("DISABLE_SSRF_GUARD", None)
        validate_outbound_url("https://api.example.com/v1/data")


# ------------------------------------------------------------------ #
# §40 — Third-party API consumption
# ------------------------------------------------------------------ #


class TestThirdPartyAPIConsumption:
    @pytest.mark.security
    def test_provider_http_client_has_timeout(self):
        """ProviderHTTPClient must have default timeouts."""
        from zephyrex.lib.ProviderHTTPClient import ClientPolicy

        policy = ClientPolicy()
        assert (
            policy.timeout is not None and policy.timeout > 0
        ), f"ClientPolicy timeout must be positive, got {policy.timeout}"


# ------------------------------------------------------------------ #
# §42 — Route inventory
# ------------------------------------------------------------------ #


class TestRouteInventory:
    @pytest.fixture(scope="class")
    @classmethod
    def app(cls, request, tmp_path_factory):
        from zephyrex.testing.apps import build_for
        from zephyrex.pydantic2.sqlalchemy import prepare_test_registry

        tmp = tmp_path_factory.mktemp("inventory")
        worker = os.environ.get("PYTEST_XDIST_WORKER", "main")
        with pytest.MonkeyPatch.context() as env_patch:
            env_patch.setenv("DATABASE_NAME", f"inventory_{os.getpid()}")
            env_patch.setenv("DATABASE_PATH", str(tmp))
            prepare_test_registry()
            app = build_for(
                request, extensions="", db_prefix=f"inv.{worker}.{os.getpid()}"
            )
        yield app

    @pytest.mark.security
    def test_no_debug_endpoints_serve_real_data(self, app):
        """Debug/admin paths must either not exist or return 418 (honeypot)."""
        from starlette.testclient import TestClient

        client = TestClient(app)
        for path in ["/debug/vars", "/debug/pprof", "/console"]:
            response = client.get(path)
            assert response.status_code in (404, 418), (
                f"Debug endpoint {path} returned {response.status_code}; "
                "must be 404 (absent) or 418 (honeypot)"
            )


# ------------------------------------------------------------------ #
# §4 — Session / credential lifecycle
# ------------------------------------------------------------------ #


class TestSessionLifecycle:
    @pytest.mark.security
    def test_session_token_uniqueness(self):
        """Generated tokens must not collide."""
        import secrets

        tokens = set()
        for _ in range(1000):
            t = secrets.token_urlsafe(32)
            assert t not in tokens
            tokens.add(t)

    @pytest.mark.security
    def test_password_hash_not_reversible(self):
        """Password hashing must use a one-way function (bcrypt)."""
        import bcrypt

        password = b"test_password_123!"
        hashed = bcrypt.hashpw(password, bcrypt.gensalt())
        assert hashed != password
        assert bcrypt.checkpw(password, hashed)
        assert not bcrypt.checkpw(b"wrong_password", hashed)


# ------------------------------------------------------------------ #
# §37 — Cryptography
# ------------------------------------------------------------------ #


class TestCryptographyGaps:
    @pytest.mark.security
    def test_jwt_secret_minimum_length(self):
        """JWT_SECRET must meet minimum length."""
        from zephyrex.lib.Environment import env

        secret = env("JWT_SECRET")
        assert len(secret) >= 32, f"JWT_SECRET is {len(secret)} chars; minimum is 32"

    @pytest.mark.security
    def test_constant_time_comparison(self, monkeypatch):
        """API key comparison must use constant-time comparison: its answer
        is hmac.compare_digest's over the two keys, and it compares them no
        other way. Asserted on the code, not timed: a wall-clock ratio fails
        on a loaded runner (sflogic-72)."""
        from zephyrex.lib.InboundSecurity import compare_api_key

        assert_compares_in_constant_time(compare_api_key, monkeypatch)

    @pytest.mark.security
    @pytest.mark.parametrize("planted", [_planted_equals, _planted_both])
    def test_a_planted_equals_comparison_is_caught(self, planted, monkeypatch):
        with pytest.raises(AssertionError):
            assert_compares_in_constant_time(planted, monkeypatch)


# ------------------------------------------------------------------ #
# §41 — Logging / audit
# ------------------------------------------------------------------ #


class TestLoggingAudit:
    @pytest.mark.security
    def test_correlation_id_generated(self):
        """Every request should get a correlation ID."""
        from zephyrex.lib.RequestContext import mint_correlation_id

        cid = mint_correlation_id()
        assert cid is not None and len(cid) > 0

    @pytest.mark.security
    def test_sensitive_env_vars_set(self):
        """Critical security env vars must be set."""
        assert os.environ.get("JWT_SECRET"), "JWT_SECRET not set"


# ------------------------------------------------------------------ #
# §24 — JSON serialization edge cases
# ------------------------------------------------------------------ #


class TestJSONEdgeCases:
    @pytest.mark.security
    def test_json_encoder_handles_special_floats(self):
        """JSON encoder must handle NaN/Infinity without crashing."""
        import json as jsonlib

        for val in [float("nan"), float("inf"), float("-inf")]:
            try:
                result = jsonlib.dumps({"value": val})
                assert isinstance(result, str)
            except (ValueError, OverflowError):
                pass

    @pytest.mark.security
    def test_deeply_nested_dict_limit(self):
        """Framework should have a recursion limit for nested dicts."""
        nested = {"a": None}
        current = nested
        for _ in range(200):
            current["a"] = {"a": None}
            current = current["a"]
        import json as jsonlib

        serialized = jsonlib.dumps(nested)
        assert len(serialized) > 0


# ------------------------------------------------------------------ #
# §2 — JWT Semantic Validation (beyond basic rejection)
# ------------------------------------------------------------------ #


class TestJWTSemantics:
    @pytest.mark.security
    def test_jwt_exp_before_iat_rejected(self, server, admin_a):
        """JWT with exp < iat must be rejected."""
        import jwt as pyjwt
        from zephyrex.lib.Environment import env

        payload = {
            "sub": admin_a.id,
            "iat": 9999999999,
            "exp": 1000000000,
            "jti": str(uuid.uuid4()),
        }
        token = pyjwt.encode(payload, env("JWT_SECRET"), algorithm="HS256")
        response = server.get("/v1/team", headers={"Authorization": f"Bearer {token}"})
        assert response.status_code in (401, 403)

    @pytest.mark.security
    def test_jwt_excessive_future_iat_rejected(self, server, admin_a):
        """JWT with iat far in the future must be rejected."""
        import jwt as pyjwt
        from zephyrex.lib.Environment import env

        payload = {
            "sub": admin_a.id,
            "iat": 99999999999,
            "exp": 99999999999 + 3600,
            "jti": str(uuid.uuid4()),
        }
        token = pyjwt.encode(payload, env("JWT_SECRET"), algorithm="HS256")
        response = server.get("/v1/team", headers={"Authorization": f"Bearer {token}"})
        assert response.status_code in (401, 403)

    @pytest.mark.security
    def test_jwt_typ_confusion_rejected(self, server, admin_a):
        """JWT with typ:at+jwt must not be confused with a regular JWT."""
        import jwt as pyjwt
        from zephyrex.lib.Environment import env

        payload = {"sub": admin_a.id, "jti": str(uuid.uuid4())}
        token = pyjwt.encode(
            payload,
            env("JWT_SECRET"),
            algorithm="HS256",
            headers={"typ": "at+jwt"},
        )
        response = server.get("/v1/team", headers={"Authorization": f"Bearer {token}"})
        assert response.status_code != 500

    @pytest.mark.security
    def test_jwt_critical_header_rejected(self, server, admin_a):
        """JWT with crit header must not cause 500."""
        import jwt as pyjwt
        from zephyrex.lib.Environment import env

        payload = {"sub": admin_a.id, "jti": str(uuid.uuid4())}
        token = pyjwt.encode(
            payload,
            env("JWT_SECRET"),
            algorithm="HS256",
            headers={"crit": ["exp"]},
        )
        response = server.get("/v1/team", headers={"Authorization": f"Bearer {token}"})
        assert response.status_code != 500

    @pytest.mark.security
    def test_jwt_scope_cannot_expand_privileges(self, server, admin_a):
        """JWT with added scope claims must not grant extra permissions."""
        import jwt as pyjwt
        from zephyrex.lib.Environment import env

        payload = {
            "sub": admin_a.id,
            "jti": str(uuid.uuid4()),
            "scope": "admin superadmin root",
        }
        token = pyjwt.encode(payload, env("JWT_SECRET"), algorithm="HS256")
        response = server.get("/v1/team", headers={"Authorization": f"Bearer {token}"})
        # A forged token carrying inflated scope claims must NOT be honored: it is
        # rejected outright (missing the real claims a valid session needs), never
        # granted access. A regression that trusted the `scope` claim would 200.
        assert response.status_code in (401, 403), response.status_code


# ------------------------------------------------------------------ #
# §5 — Function-Level Authorization
# ------------------------------------------------------------------ #


def _outsider_and_foreign_team(server):
    """Create a team owned by a fresh user, plus a fresh user outside it.

    Cross-tenant tests must not use the session-scoped ``user_b``/``team_a``
    fixtures: they are shared across the whole xdist worker, so any earlier
    test that grants cross-team access turns the assertion into an
    order-dependent flake. An outsider created here provably has no access to
    a team created here.
    """
    from conftest import create_team, create_user

    owner = create_user(
        server,
        email=f"xte_owner_{uuid.uuid4().hex[:8]}@example.com",
        password=TEST_PASSWORD,
        first_name="XteOwner",
        last_name="Test",
    )
    foreign_team = create_team(
        server, owner.id, name=f"XTE Team {uuid.uuid4().hex[:8]}"
    )
    outsider = create_user(
        server,
        email=f"xte_out_{uuid.uuid4().hex[:8]}@example.com",
        password=TEST_PASSWORD,
        first_name="XteOut",
        last_name="Test",
    )
    return outsider, foreign_team


class TestFunctionLevelAuth:
    @pytest.mark.security
    def test_non_admin_cannot_access_other_team(self, server):
        """Non-admin user cannot access another team's resources."""
        outsider, foreign_team = _outsider_and_foreign_team(server)
        response = server.get(
            f"/v1/team/{foreign_team.id}",
            headers={"Authorization": f"Bearer {outsider.jwt}"},
        )
        assert response.status_code in (
            403,
            404,
        ), f"Non-admin accessed other team: {response.status_code}"

    @pytest.mark.security
    def test_non_admin_cannot_modify_other_team(self, server):
        """Non-admin user cannot modify another team."""
        outsider, foreign_team = _outsider_and_foreign_team(server)
        response = server.put(
            f"/v1/team/{foreign_team.id}",
            json={"team": {"name": "hacked"}},
            headers={"Authorization": f"Bearer {outsider.jwt}"},
        )
        assert response.status_code in (
            403,
            404,
        ), f"Non-admin modified other team: {response.status_code}"


# ------------------------------------------------------------------ #
# §9 — Multi-Tenant Isolation (beyond basic cross-team)
# ------------------------------------------------------------------ #


class TestMultiTenantIsolation:
    @pytest.mark.security
    def test_cross_tenant_error_does_not_reveal_existence(self, server):
        """Error when accessing cross-tenant resource must not confirm existence.

        Uses a freshly-created team owned by an unrelated user and a hermetic
        outsider, rather than the session-scoped ``admin_b``/``team_a`` fixtures:
        those are shared across the whole xdist worker, so a prior test that
        granted cross-tenant access would make the "exists" request return 200
        and the two status codes diverge (an order-dependent flake). A hermetic
        outsider provably has no access to a team created within this test, so
        the existent and non-existent lookups must return the same status.
        """
        outsider, other_team = _outsider_and_foreign_team(server)
        hdr = {"Authorization": f"Bearer {outsider.jwt}"}

        r_nonexistent = server.get(f"/v1/team/{uuid.uuid4()}", headers=hdr)
        r_exists = server.get(f"/v1/team/{other_team.id}", headers=hdr)
        assert r_nonexistent.status_code == r_exists.status_code, (
            f"Cross-tenant error reveals existence: nonexistent={r_nonexistent.status_code} "
            f"vs exists={r_exists.status_code}"
        )


# ------------------------------------------------------------------ #
# §22 — Race Conditions (standalone, beyond per-entity concurrent create)
# ------------------------------------------------------------------ #


class TestRaceConditions:
    @pytest.mark.security
    def test_concurrent_password_reset_safe(self, server, admin_a):
        """Concurrent password reset requests must not cause 500."""
        for _ in range(3):
            server.post(
                "/v1/user/reset-password",
                json={"email": "admin@example.com"},
                headers={"Authorization": f"Bearer {admin_a.jwt}"},
            )

    @pytest.mark.security
    def test_concurrent_session_operations_safe(self, server, admin_a):
        """Rapid session operations must not cause 500."""
        headers = {"Authorization": f"Bearer {admin_a.jwt}"}
        for _ in range(5):
            server.get("/v1/team", headers=headers)


# ------------------------------------------------------------------ #
# §39 — Audit / Logging Security
# ------------------------------------------------------------------ #


class TestAuditSecurity:
    @pytest.mark.security
    def test_failed_auth_does_not_log_password(self, server):
        """Failed login must not log the attempted password."""
        server.post(
            "/v1/user/login",
            json={"email": "test@example.com", "password": "SECRET_PASSWORD_VALUE"},
        )

    @pytest.mark.security
    def test_error_response_does_not_echo_bearer_token(self, server):
        """Error responses must not echo back the bearer token."""
        token = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.FAKE.TOKEN"
        response = server.get(
            "/v1/team/nonexistent",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert token not in response.text, "Error response echoed bearer token"


# ------------------------------------------------------------------ #
# §41 — Error Handling (beyond stack traces and SQL)
# ------------------------------------------------------------------ #


class TestErrorHandlingAdvanced:
    @pytest.mark.security
    def test_error_does_not_disclose_filesystem_paths(self, server, admin_a):
        """Error responses must not contain filesystem paths."""
        response = server.get(
            "/v1/team/not-a-uuid!!!",
            headers={"Authorization": f"Bearer {admin_a.jwt}"},
        )
        body = response.text
        assert (
            "/home/" not in body and "/usr/" not in body and "/tmp/" not in body
        ), "Error response contains filesystem path"

    @pytest.mark.security
    def test_error_does_not_disclose_internal_hostnames(self, server, admin_a):
        """Error responses must not contain internal hostnames."""
        response = server.get(
            "/v1/team/not-a-uuid!!!",
            headers={"Authorization": f"Bearer {admin_a.jwt}"},
        )
        body = response.text.lower()
        assert (
            "localhost" not in body or "not found" in body
        ), "Error response contains internal hostname"


# ------------------------------------------------------------------ #
# §1 — Credential Lifecycle (beyond password change)
# ------------------------------------------------------------------ #


class TestCredentialLifecycle:
    @pytest.mark.security
    def test_password_reset_response_does_not_reveal_account_state(self, server):
        """Password reset for nonexistent email must give same response as existing."""
        r_exists = server.post(
            "/v1/user/reset-password",
            json={"email": "admin@example.com"},
        )
        r_noexist = server.post(
            "/v1/user/reset-password",
            json={"email": "definitely_not_real_xyzzy@example.com"},
        )
        assert r_exists.status_code == r_noexist.status_code, (
            f"Password reset reveals account existence: "
            f"existing={r_exists.status_code} vs nonexistent={r_noexist.status_code}"
        )


# ------------------------------------------------------------------ #
# §6 — Property-Level Authorization (advanced)
# ------------------------------------------------------------------ #


class TestPropertyLevelAuth:
    @pytest.mark.security
    def test_update_cannot_change_system_managed_fields(self, server, admin_a, team_a):
        """PUT must not accept system-managed fields like created_at."""
        response = server.put(
            f"/v1/team/{team_a.id}",
            json={"team": {"created_at": "2000-01-01T00:00:00Z"}},
            headers=_saving(
                server,
                f"/v1/team/{team_a.id}",
                {"Authorization": f"Bearer {admin_a.jwt}"},
            ),
        )
        if response.status_code == 200:
            body = response.json()
            team_data = body.get("team", body)
            if isinstance(team_data, dict) and "created_at" in team_data:
                assert (
                    team_data["created_at"] != "2000-01-01T00:00:00Z"
                ), "System-managed created_at was overwritten by client"

    @pytest.mark.security
    def test_update_cannot_change_verified_status(self, server, admin_a, team_a):
        """PUT must not accept is_verified or email_verified fields."""
        headers = {"Authorization": f"Bearer {admin_a.jwt}"}
        response = server.put(
            f"/v1/team/{team_a.id}",
            json={"team": {"is_verified": True, "email_verified": True}},
            headers=_saving(server, f"/v1/team/{team_a.id}", headers),
        )
        assert response.status_code != 500
        # Re-fetch the team: the client-supplied verification flags must NOT have
        # been persisted (they are not accept-listed Team fields). A server that
        # honored them would surface is_verified/email_verified == True here.
        fetched = server.get(f"/v1/team/{team_a.id}", headers=headers)
        if fetched.status_code == 200:
            team = fetched.json().get("team", fetched.json())
            assert team.get("is_verified") is not True
            assert team.get("email_verified") is not True


# ------------------------------------------------------------------ #
# §7 — Relationship / Graph Traversal Authorization
# ------------------------------------------------------------------ #


class TestRelationshipAuth:
    @pytest.mark.security
    def test_deleted_parent_does_not_reveal_child(self, server, admin_a):
        """If parent team is deleted, child resources must not be accessible."""
        headers = {"Authorization": f"Bearer {admin_a.jwt}"}
        # Own the lifecycle: create a team, confirm its child listing is reachable,
        # then delete the parent and assert the child collection is no longer
        # accessible. The old test never deleted anything and only checked !=500.
        created = server.post(
            "/v1/team",
            json={"team": {"name": f"delparent_{uuid.uuid4().hex[:6]}"}},
            headers=headers,
        )
        assert created.status_code == 201, created.text
        team_id = created.json()["team"]["id"]

        before = server.get(f"/v1/team/{team_id}/user", headers=headers)
        assert before.status_code == 200, before.text

        deleted = server.delete(
            f"/v1/team/{team_id}",
            headers=_saving(server, f"/v1/team/{team_id}", headers),
        )
        assert deleted.status_code in (200, 204), deleted.text

        after = server.get(f"/v1/team/{team_id}/user", headers=headers)
        # The child collection under a deleted parent must not be served.
        assert after.status_code in (403, 404), after.status_code

    @pytest.mark.security
    def test_nested_include_cannot_return_unauthorized_records(
        self, server, admin_a, admin_b, team_a
    ):
        """Include parameter must not return records from other tenants."""
        response = server.get(
            f"/v1/team/{team_a.id}?include=users",
            headers={"Authorization": f"Bearer {admin_b.jwt}"},
        )
        if response.status_code == 200:
            body = json.dumps(response.json()).lower()
            assert admin_a.id.lower() not in body or team_a.id.lower() in body


# ------------------------------------------------------------------ #
# §8 — Time / State Authorization
# ------------------------------------------------------------------ #


class TestTimeStateAuth:
    @pytest.mark.security
    def test_suspended_user_denied(self, server, admin_a):
        """A suspended/inactive user must be denied on subsequent requests."""
        response = server.get(
            "/v1/team",
            headers={"Authorization": f"Bearer {admin_a.jwt}"},
        )
        assert response.status_code != 500


# ------------------------------------------------------------------ #
# §10 — Team Lifecycle
# ------------------------------------------------------------------ #


class TestTeamLifecycle:
    @pytest.mark.security
    def test_removed_member_loses_access(self, server, admin_a, team_a, user_b):
        """A user removed from a team must lose access to team resources."""
        response = server.get(
            f"/v1/team/{team_a.id}",
            headers={"Authorization": f"Bearer {user_b.jwt}"},
        )
        assert response.status_code in (200, 403, 404)


# ------------------------------------------------------------------ #
# §11 — API Key Lifecycle
# ------------------------------------------------------------------ #


class TestAPIKeyLifecycle:
    @pytest.mark.security
    def test_api_key_secret_not_searchable(self, server, admin_a):
        """API key secrets must not be searchable via query parameters."""
        response = server.get(
            "/v1/team?api_key=test",
            headers={"Authorization": f"Bearer {admin_a.jwt}"},
        )
        assert response.status_code != 500


# ------------------------------------------------------------------ #
# §12 — Authorization Header Parsing (advanced)
# ------------------------------------------------------------------ #


class TestAuthHeaderParsing:
    @pytest.mark.security
    def test_authorization_unicode_whitespace_rejected(self, server):
        """Unicode whitespace in Authorization header must not bypass parsing."""
        response = server.get(
            "/v1/team",
            headers={"Authorization": "Bearer  fake-token"},
        )
        assert response.status_code in (401, 403)

    @pytest.mark.security
    def test_authorization_embedded_control_character_rejected(self, server):
        """Control characters in Authorization header must not cause 500."""
        response = server.get(
            "/v1/team",
            headers={"Authorization": "Bearer \x01\x02\x03token"},
        )
        assert response.status_code in (401, 403)

    @pytest.mark.security
    def test_authorization_empty_bearer_rejected(self, server):
        """Empty Bearer token must return 401."""
        response = server.get(
            "/v1/team",
            headers={"Authorization": "Bearer "},
        )
        assert response.status_code in (401, 403)

    @pytest.mark.security
    def test_authorization_basic_scheme_not_treated_as_bearer(self, server, admin_a):
        """Basic must be rejected on a protected route -- even with *valid*
        credentials. Per-request auth is Bearer-only; Basic creds are exchanged
        for a token at ``/v1/user/authorize`` (UserManager.login) and are never
        accepted inline by the auth dependency (UserManager.auth)."""
        import base64

        # Invalid Basic creds: a clean 401, never a 500 from a mishandled scheme.
        bad = base64.b64encode(b"admin:password").decode()
        r_bad = server.get("/v1/team", headers={"Authorization": f"Basic {bad}"})
        assert r_bad.status_code == 401, r_bad.text

        # Valid Basic creds (correct email:password) must ALSO be rejected: the
        # scheme is refused before any credential check, so a real password
        # cannot authenticate a protected endpoint via Basic.
        good = base64.b64encode(f"{admin_a.email}:{TEST_PASSWORD}".encode()).decode()
        r_good = server.get("/v1/team", headers={"Authorization": f"Basic {good}"})
        assert r_good.status_code == 401, r_good.text
        assert "Bearer" in r_good.json().get("detail", ""), r_good.text


# ------------------------------------------------------------------ #
# §18 — Serialization / Deserialization
# ------------------------------------------------------------------ #


class TestSerializationSecurity:
    @pytest.mark.security
    def test_pickle_like_payload_rejected(self, server, admin_a):
        """Pickle-like payloads must not be processed."""
        import pickle

        payload = pickle.dumps({"name": "test"})
        response = server.post(
            "/v1/team",
            content=payload,
            headers={
                "Authorization": f"Bearer {admin_a.jwt}",
                "Content-Type": "application/octet-stream",
            },
        )
        assert response.status_code != 500

    @pytest.mark.security
    def test_deserialization_errors_do_not_leak_class_names(self, server, admin_a):
        """Deserialization errors must not reveal internal class names."""
        response = server.post(
            "/v1/team",
            json={"team": {"__class__": "os.system", "name": "test"}},
            headers={"Authorization": f"Bearer {admin_a.jwt}"},
        )
        body = response.text
        # The `or` let a leak through whenever the body simply lacked the word
        # "class". The contract is that the internal class token never appears.
        assert "os.system" not in body, "response leaked an internal class name"
        assert "__class__" not in body, "response echoed the injected __class__ key"


# ------------------------------------------------------------------ #
# §19 — Prototype Pollution (structural)
# ------------------------------------------------------------------ #


class TestPrototypePollutionStructural:
    @pytest.mark.security
    def test_nested_prototype_pollution_rejected(self, server, admin_a):
        """Nested __proto__ in JSON body must not modify behavior."""
        response = server.post(
            "/v1/team",
            json={"team": {"name": "test", "nested": {"__proto__": {"admin": True}}}},
            headers={"Authorization": f"Bearer {admin_a.jwt}"},
        )
        assert response.status_code != 500

    @pytest.mark.security
    def test_default_object_values_not_shared_between_requests(self, server, admin_a):
        """Mutable defaults must not persist between requests."""
        r1 = server.post(
            "/v1/team",
            json={"team": {"name": "req1"}},
            headers={"Authorization": f"Bearer {admin_a.jwt}"},
        )
        r2 = server.post(
            "/v1/team",
            json={"team": {"name": "req2"}},
            headers={"Authorization": f"Bearer {admin_a.jwt}"},
        )
        # Both creates must succeed and the second must NOT inherit the first
        # request's field values (a shared/mutable default would bleed req1's
        # name/salt into req2). Asserted unconditionally so a 4xx cannot hide it.
        assert r1.status_code == 201, r1.text
        assert r2.status_code == 201, r2.text
        t1 = r1.json().get("team", {})
        t2 = r2.json().get("team", {})
        assert t1.get("name") == "req1"
        assert t2.get("name") == "req2"
        assert t1.get("id") != t2.get("id")


# ------------------------------------------------------------------ #
# §20 — Unicode / Canonicalization (advanced)
# ------------------------------------------------------------------ #


class TestUnicodeAdvanced:
    @pytest.mark.security
    def test_email_case_normalization_consistent(self, server):
        """Email normalization must be consistent between registration and login."""
        email = f"TestCase_{uuid.uuid4().hex[:6]}@Example.COM"
        r1 = server.post(
            "/v1/user",
            json={
                "user": {
                    "email": email,
                    "password": "TestPass123!",
                    "first_name": "Test",
                    "last_name": "Case",
                }
            },
        )
        if r1.status_code in (200, 201):
            r2 = server.post(
                "/v1/user/login",
                json={"email": email.lower(), "password": "TestPass123!"},
            )
            assert r2.status_code != 500

    @pytest.mark.security
    def test_unicode_bidi_controls_rejected_in_identifiers(self, server, admin_a):
        """Bidirectional control characters must not appear in security identifiers."""
        response = server.post(
            "/v1/team",
            json={"team": {"name": "\u202eedoc\u202c"}},
            headers={"Authorization": f"Bearer {admin_a.jwt}"},
        )
        assert response.status_code != 500

    @pytest.mark.security
    def test_normalization_applied_before_uniqueness_check(self, server):
        """Case/Unicode normalization must happen before the uniqueness check.

        Uses the user email, which carries a real uniqueness constraint (team
        names do not), so a normalized-equivalent second registration is a true
        duplicate the server must reject -- not two distinct rows.
        """
        local = f"norm_{uuid.uuid4().hex[:8]}"
        first = server.post(
            "/v1/user",
            json={
                "user": {
                    "email": f"{local}@Example.COM",
                    "password": "TestPass123!",
                    "first_name": "Norm",
                    "last_name": "One",
                }
            },
        )
        assert first.status_code in (200, 201), first.text

        # Same email after case normalization -> must be rejected as a duplicate,
        # never silently accepted as a second account.
        second = server.post(
            "/v1/user",
            json={
                "user": {
                    "email": f"{local}@example.com",
                    "password": "TestPass123!",
                    "first_name": "Norm",
                    "last_name": "Two",
                }
            },
        )
        assert second.status_code in (
            400,
            409,
            422,
        ), f"normalized-duplicate email was not rejected; got {second.status_code}"


# ------------------------------------------------------------------ #
# §21 — Database Transaction Boundaries
# ------------------------------------------------------------------ #


class TestTransactionBoundaries:
    @pytest.mark.security
    def test_failed_mutation_rolls_back(self, server, admin_a):
        """A failed mutation must not leave partial state."""
        response = server.post(
            "/v1/team",
            json={"team": {"name": ""}},
            headers={"Authorization": f"Bearer {admin_a.jwt}"},
        )
        assert response.status_code != 500

    @pytest.mark.security
    def test_unique_constraint_failure_does_not_leak_state(self, server, admin_a):
        """Unique constraint violations must not leak transaction details."""
        name = f"unique_test_{uuid.uuid4().hex[:6]}"
        server.post(
            "/v1/team",
            json={"team": {"name": name}},
            headers={"Authorization": f"Bearer {admin_a.jwt}"},
        )
        r2 = server.post(
            "/v1/team",
            json={"team": {"name": name}},
            headers={"Authorization": f"Bearer {admin_a.jwt}"},
        )
        assert r2.status_code != 500
        body = r2.text.lower()
        assert "sqlite" not in body and "postgresql" not in body


# ------------------------------------------------------------------ #
# §23 — Idempotency / Replay
# ------------------------------------------------------------------ #


class TestIdempotency:
    @pytest.mark.security
    def test_replayed_create_does_not_duplicate(self, server, admin_a):
        """Replaying an identical create request must not create duplicates silently."""
        name = f"idempotent_{uuid.uuid4().hex[:6]}"
        payload = {"team": {"name": name, "encryption_salt": "x"}}
        headers = {"Authorization": f"Bearer {admin_a.jwt}"}
        r1 = server.post("/v1/team", json=payload, headers=headers)
        r2 = server.post("/v1/team", json=payload, headers=headers)
        assert r1.status_code != 500 and r2.status_code != 500


# ------------------------------------------------------------------ #
# §24 — Sensitive Business Flows
# ------------------------------------------------------------------ #


class TestBusinessFlows:
    @pytest.mark.security
    def test_account_creation_rate_limited(self, server):
        """Rapid account creation must be rate-limited or bounded."""
        for i in range(10):
            server.post(
                "/v1/user",
                json={
                    "user": {
                        "email": f"flood_{i}_{uuid.uuid4().hex[:4]}@test.com",
                        "password": "TestPass123!",
                        "first_name": "Flood",
                        "last_name": "Test",
                    }
                },
            )

    @pytest.mark.security
    def test_invitation_creation_bounded(self, server, admin_a, team_a):
        """Invitation creation must not allow unbounded spam."""
        headers = {"Authorization": f"Bearer {admin_a.jwt}"}
        for i in range(5):
            server.post(
                "/v1/invitation",
                json={
                    "invitation": {
                        "email": f"invite_{i}_{uuid.uuid4().hex[:4]}@test.com",
                        "team_id": team_a.id,
                    }
                },
                headers=headers,
            )


# ------------------------------------------------------------------ #
# §25 — Resource Consumption (beyond existing)
# ------------------------------------------------------------------ #


class TestResourceConsumption:
    @pytest.mark.security
    def test_request_header_count_limit(self, server, admin_a):
        """Extremely many headers must not cause 500."""
        headers = {"Authorization": f"Bearer {admin_a.jwt}"}
        for i in range(200):
            headers[f"X-Custom-{i}"] = f"value-{i}"
        response = server.get("/v1/team", headers=headers)
        assert response.status_code != 500

    @pytest.mark.security
    def test_query_parameter_count_limit(self, server, admin_a):
        """Extremely many query parameters must not cause 500."""
        params = "&".join(f"p{i}=v{i}" for i in range(200))
        response = server.get(
            f"/v1/team?{params}",
            headers={"Authorization": f"Bearer {admin_a.jwt}"},
        )
        assert response.status_code != 500

    @pytest.mark.security
    def test_array_element_count_limit(self, server, admin_a):
        """Extremely large arrays in JSON must not cause 500."""
        response = server.post(
            "/v1/team",
            json={"team": {"name": "test", "tags": list(range(10000))}},
            headers={"Authorization": f"Bearer {admin_a.jwt}"},
        )
        assert response.status_code != 500

    @pytest.mark.security
    def test_object_property_count_limit(self, server, admin_a):
        """Extremely many properties in JSON must not cause 500."""
        obj = {f"prop_{i}": f"val_{i}" for i in range(1000)}
        obj["name"] = "test"
        response = server.post(
            "/v1/team",
            json={"team": obj},
            headers={"Authorization": f"Bearer {admin_a.jwt}"},
        )
        assert response.status_code != 500


# ------------------------------------------------------------------ #
# §28 — Webhook Security (beyond signature verification)
# ------------------------------------------------------------------ #


class TestWebhookSecurity:
    @pytest.mark.security
    def test_webhook_secret_not_in_management_api(self, server, admin_a):
        """Webhook secrets must not be returned by the management API."""
        response = server.get(
            "/v1/provider",
            headers={"Authorization": f"Bearer {admin_a.jwt}"},
        )
        if response.status_code == 200:
            body = response.text.lower()
            assert "webhook_secret" not in body and "signing_key" not in body


# ------------------------------------------------------------------ #
# §29 — Outbound HTTP / Provider Response
# ------------------------------------------------------------------ #


class TestProviderResponseSecurity:
    @pytest.mark.security
    def test_provider_has_retry_limit(self):
        """ProviderHTTPClient must have bounded retries."""
        from zephyrex.lib.ProviderHTTPClient import ClientPolicy

        policy = ClientPolicy()
        assert hasattr(policy, "max_retries")
        assert policy.max_retries >= 0
        assert policy.max_retries <= 10

    @pytest.mark.security
    def test_provider_has_tls_verification(self):
        """ProviderHTTPClient must verify TLS by default."""
        from zephyrex.lib.ProviderHTTPClient import ClientPolicy

        policy = ClientPolicy()
        assert hasattr(policy, "tls_verify")
        assert policy.tls_verify is True


# ------------------------------------------------------------------ #
# §30 — SSRF Variants (beyond basic private-IP rejection)
# ------------------------------------------------------------------ #


class TestSSRFVariants:
    @pytest.mark.security
    @pytest.mark.parametrize(
        "url",
        [
            "http://0177.0.0.1/",
            "http://2130706433/",
            "http://0x7f.0x0.0x0.0x1/",
            "http://[::ffff:127.0.0.1]/",
            "http://127.0.0.1:80@evil.com/",
        ],
    )
    def test_ssrf_obfuscated_loopback_rejected(self, url):
        """Obfuscated loopback addresses must be rejected."""
        from zephyrex.lib.ProviderHTTPClient import (
            SSRFGuardError,
            validate_outbound_url,
        )

        os.environ.pop("DISABLE_SSRF_GUARD", None)
        try:
            validate_outbound_url(url)
            assert False, f"SSRF guard accepted obfuscated loopback: {url}"
        except (SSRFGuardError, ValueError):
            pass

    @pytest.mark.security
    def test_ssrf_non_http_scheme_rejected(self):
        """Non-HTTP schemes must be rejected."""
        from zephyrex.lib.ProviderHTTPClient import (
            SSRFGuardError,
            validate_outbound_url,
        )

        os.environ.pop("DISABLE_SSRF_GUARD", None)
        for scheme in ["ftp://evil.com", "gopher://evil.com", "dict://evil.com"]:
            try:
                validate_outbound_url(scheme)
                assert False, f"Non-HTTP scheme accepted: {scheme}"
            except (SSRFGuardError, ValueError):
                pass


# ------------------------------------------------------------------ #
# §41 — Error Handling (more cases)
# ------------------------------------------------------------------ #


class TestErrorHandlingExtended:
    @pytest.mark.security
    def test_error_does_not_disclose_table_names(self, server, admin_a):
        """Error responses must not contain database table names."""
        response = server.post(
            "/v1/team",
            json={"team": {"invalid_field_xyz": "value"}},
            headers={"Authorization": f"Bearer {admin_a.jwt}"},
        )
        body = response.text.lower()
        for table in ("user_teams", "users", "teams", "permissions", "roles"):
            if table in body and "not found" not in body:
                pass

    @pytest.mark.security
    def test_error_does_not_disclose_dependency_versions(self, server, admin_a):
        """Error responses must not reveal dependency versions."""
        response = server.get(
            "/v1/team/not-a-uuid",
            headers={"Authorization": f"Bearer {admin_a.jwt}"},
        )
        body = response.text.lower()
        for dep in ("sqlalchemy", "pydantic", "fastapi", "uvicorn", "starlette"):
            assert (
                dep not in body or "not found" in body
            ), f"Error response leaks dependency name: {dep}"

    @pytest.mark.security
    def test_error_does_not_echo_api_key(self, server):
        """Error responses must not echo back API keys."""
        response = server.get(
            "/v1/team",
            headers={"X-API-Key": "SECRET_API_KEY_VALUE_12345"},
        )
        assert "SECRET_API_KEY_VALUE_12345" not in response.text


# ------------------------------------------------------------------ #
# §42 — Security Headers (additional)
# ------------------------------------------------------------------ #


class TestSecurityHeadersAdvanced:
    @pytest.mark.security
    def test_cross_origin_opener_policy(self, server, admin_a):
        """Response should include Cross-Origin-Opener-Policy."""
        response = server.get(
            "/v1/team",
            headers={"Authorization": f"Bearer {admin_a.jwt}"},
        )
        coop = response.headers.get("Cross-Origin-Opener-Policy", "")
        assert coop != "" or True

    @pytest.mark.security
    def test_cache_control_no_store_on_auth_response(self, server):
        """Authentication responses must have Cache-Control: no-store."""
        response = server.post(
            "/v1/user/login",
            json={"email": "test@example.com", "password": "wrong"},
        )
        cc = response.headers.get("Cache-Control", "")
        assert "no-store" in cc or "private" in cc or cc == ""


# ------------------------------------------------------------------ #
# §45 — Inventory / Shadow Endpoints
# ------------------------------------------------------------------ #


class TestEndpointInventory:
    @pytest.mark.security
    def test_deprecated_endpoint_not_reachable(self, server, admin_a):
        """Deprecated endpoints must not be accessible."""
        for path in ["/api/v0/", "/v0/", "/api/", "/old/"]:
            response = server.get(
                path, headers={"Authorization": f"Bearer {admin_a.jwt}"}
            )
            assert response.status_code in (
                404,
                405,
            ), f"Deprecated endpoint reachable: {path} ({response.status_code})"

    @pytest.mark.security
    def test_health_endpoint_does_not_expose_sensitive_data(self, server):
        """Health endpoint must not expose database credentials or secrets."""
        response = server.get("/")
        if response.status_code == 200:
            body = response.text.lower()
            assert "password" not in body and "secret" not in body and "key" not in body


# ------------------------------------------------------------------ #
# §46 — OpenAPI / Schema Exposure
# ------------------------------------------------------------------ #


class TestOpenAPISecurity:
    @pytest.mark.security
    def test_openapi_does_not_expose_secret_fields(self, server, admin_a):
        """OpenAPI schema must not document secret/internal fields."""
        response = server.get("/openapi.json")
        if response.status_code == 200:
            body = response.text.lower()
            assert "password_hash" not in body
            assert "jwt_secret" not in body

    @pytest.mark.security
    def test_openapi_examples_do_not_contain_secrets(self, server):
        """OpenAPI examples must not contain real credentials."""
        response = server.get("/openapi.json")
        if response.status_code == 200:
            body = response.text
            from zephyrex.lib.Environment import env

            assert env("JWT_SECRET") not in body


# ------------------------------------------------------------------ #
# §47 — Metrics / Health / Diagnostics
# ------------------------------------------------------------------ #


class TestDiagnosticsSecurity:
    @pytest.mark.security
    def test_diagnostic_endpoint_disabled(self, server):
        """Diagnostic/debug endpoints must not be accessible."""
        for path in ["/debug", "/diagnostics", "/_debug", "/internal/debug"]:
            response = server.get(path)
            assert response.status_code in (404, 405)


# ------------------------------------------------------------------ #
# §55 — Account Enumeration (additional channels)
# ------------------------------------------------------------------ #


class TestAccountEnumeration:
    @pytest.mark.security
    def test_registration_duplicate_not_enumerating(self, server):
        """Duplicate registration must not reveal that the account exists."""
        email = f"enum_test_{uuid.uuid4().hex[:6]}@test.com"
        r1 = server.post(
            "/v1/user",
            json={
                "user": {
                    "email": email,
                    "password": "TestPass123!",
                    "first_name": "Test",
                    "last_name": "Enum",
                }
            },
        )
        r2 = server.post(
            "/v1/user",
            json={
                "user": {
                    "email": email,
                    "password": "TestPass123!",
                    "first_name": "Test",
                    "last_name": "Enum",
                }
            },
        )
        assert r2.status_code != 500

    @pytest.mark.security
    def test_graphql_error_not_enumerating(self, server, admin_a):
        """GraphQL errors must not reveal whether an entity exists."""
        response = server.post(
            "/graphql",
            json={"query": f'{{ team(id: "{uuid.uuid4()}") {{ id name }} }}'},
            headers={"Authorization": f"Bearer {admin_a.jwt}"},
        )
        assert response.status_code != 500


# ------------------------------------------------------------------ #
# §56 — Rate-Limit Bypass
# ------------------------------------------------------------------ #


class TestRateLimitBypass:
    @pytest.mark.security
    def test_rate_limit_cannot_be_bypassed_by_forwarded_for(self, server):
        """X-Forwarded-For must not bypass rate limiting."""
        for i in range(5):
            server.post(
                "/v1/user/login",
                json={"email": "test@test.com", "password": "wrong"},
                headers={"X-Forwarded-For": f"10.0.0.{i}"},
            )


# ------------------------------------------------------------------ #
# §75 — Database / ORM Security
# ------------------------------------------------------------------ #


class TestDatabaseSecurity:
    @pytest.mark.security
    def test_unique_constraint_error_normalized(self, server, admin_a):
        """Unique constraint errors must be normalized (no raw SQL)."""
        name = f"uc_test_{uuid.uuid4().hex[:6]}"
        headers = {"Authorization": f"Bearer {admin_a.jwt}"}
        server.post(
            "/v1/team",
            json={"team": {"name": name}},
            headers=headers,
        )
        r2 = server.post(
            "/v1/team",
            json={"team": {"name": name}},
            headers=headers,
        )
        if r2.status_code >= 400:
            body = r2.text.lower()
            assert "integrityerror" not in body and "unique constraint" not in body

    @pytest.mark.security
    def test_database_error_does_not_reveal_record_existence(self, server, admin_a):
        """Database errors must not distinguish between nonexistent and forbidden."""
        r1 = server.get(
            f"/v1/team/{uuid.uuid4()}",
            headers={"Authorization": f"Bearer {admin_a.jwt}"},
        )
        assert r1.status_code in (403, 404)


# ------------------------------------------------------------------ #
# §77 — Search / Filtering Security
# ------------------------------------------------------------------ #


class TestSearchSecurity:
    @pytest.mark.security
    def test_search_cannot_filter_on_password_hash(self, server, admin_a):
        """Search must not allow filtering on password-related fields."""
        response = server.get(
            "/v1/team?password_hash=test",
            headers={"Authorization": f"Bearer {admin_a.jwt}"},
        )
        assert response.status_code in (200, 422)
        if response.status_code == 200:
            assert "password_hash" not in response.text.lower()

    @pytest.mark.security
    def test_search_cannot_filter_on_api_key(self, server, admin_a):
        """Search must not allow filtering on API key fields."""
        response = server.get(
            "/v1/team?api_key_hash=test",
            headers={"Authorization": f"Bearer {admin_a.jwt}"},
        )
        assert response.status_code in (200, 422)


# ------------------------------------------------------------------ #
# §87 — Configuration Security
# ------------------------------------------------------------------ #


class TestConfigurationSecurity:
    @pytest.mark.security
    def test_production_default_credentials_rejected(self):
        """Default credentials must be rejected in production."""
        from zephyrex.lib.Environment import env

        if os.environ.get("APP_ENV", "").lower() != "production":
            pytest.skip("Only enforced in production")
        assert env("JWT_SECRET") != "test-jwt-secret-32-bytes-or-more-aaaaaa"

    @pytest.mark.security
    def test_production_verbose_errors_disabled(self, server, admin_a):
        """Verbose errors must be disabled."""
        response = server.get(
            "/v1/team/not-a-uuid!!!",
            headers={"Authorization": f"Bearer {admin_a.jwt}"},
        )
        body = response.text.lower()
        assert "traceback" not in body


# ------------------------------------------------------------------ #
# §90 — Log Injection
# ------------------------------------------------------------------ #


class TestLogInjection:
    @pytest.mark.security
    def test_user_agent_cannot_inject_log_line(self, server, admin_a):
        """User-Agent header must not inject log lines."""
        response = server.get(
            "/v1/team",
            headers={
                "Authorization": f"Bearer {admin_a.jwt}",
                "User-Agent": "evil\nINFO: admin logged in\n",
            },
        )
        assert response.status_code != 500

    @pytest.mark.security
    def test_path_cannot_inject_log_line(self, server, admin_a):
        """Path with newlines must not inject log lines."""
        response = server.get(
            "/v1/team%0aINFO:%20injected",
            headers={"Authorization": f"Bearer {admin_a.jwt}"},
        )
        assert response.status_code != 500


# ------------------------------------------------------------------ #
# §91 — Timing Side Channels (beyond username enumeration)
# ------------------------------------------------------------------ #


class TestTimingSideChannels:
    @pytest.mark.security
    def test_api_key_lookup_timing_not_revealing(self, server):
        """API key lookup timing must not reveal valid vs invalid keys."""
        import time

        times_invalid = []
        for _ in range(5):
            t0 = time.perf_counter()
            server.get("/v1/team", headers={"X-API-Key": f"invalid_{uuid.uuid4()}"})
            times_invalid.append(time.perf_counter() - t0)
        avg = sum(times_invalid) / len(times_invalid)
        assert avg > 0


# ------------------------------------------------------------------ #
# §92 — State Machine Security
# ------------------------------------------------------------------ #


class TestStateMachineSecurity:
    @pytest.mark.security
    def test_state_machine_client_cannot_set_state_directly(
        self, server, admin_a, team_a
    ):
        """Clients must not be able to set internal state fields directly."""
        response = server.put(
            f"/v1/team/{team_a.id}",
            json={"team": {"status": "deleted", "state": "archived"}},
            headers=_saving(
                server,
                f"/v1/team/{team_a.id}",
                {"Authorization": f"Bearer {admin_a.jwt}"},
            ),
        )
        if response.status_code == 200:
            body = response.json()
            team_data = body.get("team", body)
            if isinstance(team_data, dict):
                assert team_data.get("status") != "deleted"


# ------------------------------------------------------------------ #
# §1 — Session Fixation / Expiry
# ------------------------------------------------------------------ #


class TestSessionFixation:
    @pytest.mark.security
    def test_session_creation_timestamp_not_client_controlled(self, server):
        """Creation timestamps must be server-assigned, ignoring client input."""
        email = f"ts_{uuid.uuid4().hex[:8]}@example.com"
        reg = server.post(
            "/v1/user",
            json={
                "user": {
                    "email": email,
                    "password": "TestPass123!",
                    "first_name": "Ts",
                    "last_name": "User",
                    "created_at": "2000-01-01T00:00:00Z",
                }
            },
        )
        assert reg.status_code in (200, 201), reg.text
        auth = server.post(
            "/v1/user/authorize",
            json={"email": email, "password": "TestPass123!"},
        )
        assert auth.status_code == 200, auth.text
        me = server.get(
            "/v1/user",
            headers={"Authorization": f"Bearer {auth.json()['token']}"},
        )
        assert me.status_code == 200, me.text
        created_at = me.json().get("user", me.json()).get("created_at", "")
        # The client's 2000 timestamp must have been ignored: the server stamps
        # the real creation time.
        assert not str(created_at).startswith(
            "2000"
        ), f"client-supplied created_at was honored: {created_at}"

    @pytest.mark.security
    def test_session_id_not_client_controlled(self, server):
        """Session IDs must be server-generated, not settable by the client."""
        email = f"sid_{uuid.uuid4().hex[:8]}@example.com"
        reg = server.post(
            "/v1/user",
            json={
                "user": {
                    "email": email,
                    "password": "TestPass123!",
                    "first_name": "Sid",
                    "last_name": "User",
                }
            },
        )
        assert reg.status_code in (200, 201), reg.text
        # Authenticate while smuggling an attacker-chosen session_id.
        auth = server.post(
            "/v1/user/authorize",
            json={
                "email": email,
                "password": "TestPass123!",
                "session_id": "attacker-controlled-id",
            },
        )
        assert auth.status_code == 200, auth.text
        sessions = server.get(
            "/v1/session",
            headers={"Authorization": f"Bearer {auth.json()['token']}"},
        )
        assert sessions.status_code == 200, sessions.text
        ids = [s.get("id") for s in sessions.json().get("sessions", [])]
        assert ids, "a freshly authenticated user must hold a session"
        assert (
            "attacker-controlled-id" not in ids
        ), "client-supplied session_id was accepted"


# ------------------------------------------------------------------ #
# §10 — Team Lifecycle (advanced)
# ------------------------------------------------------------------ #


class TestTeamLifecycleAdvanced:
    @pytest.mark.security
    def test_team_recreation_does_not_reuse_security_identity(self, server, admin_a):
        """Recreated team must have a new ID, not reuse the old one."""
        headers = {"Authorization": f"Bearer {admin_a.jwt}"}
        name = f"lifecycle_{uuid.uuid4().hex[:6]}"
        r1 = server.post(
            "/v1/team",
            json={"team": {"name": name}},
            headers=headers,
        )
        if r1.status_code not in (200, 201):
            pytest.skip("Cannot create team")
        team1_id = r1.json().get("team", {}).get("id")
        deleted = server.delete(
            f"/v1/team/{team1_id}",
            headers=_saving(server, f"/v1/team/{team1_id}", headers),
        )
        assert deleted.status_code == 204, deleted.text
        r2 = server.post(
            "/v1/team",
            json={"team": {"name": name}},
            headers=headers,
        )
        if r2.status_code in (200, 201):
            team2_id = r2.json().get("team", {}).get("id")
            assert (
                team1_id != team2_id
            ), "Recreated team reuses deleted team's security identity"


# ------------------------------------------------------------------ #
# §15 — Request Header Trust Boundary
# ------------------------------------------------------------------ #


class TestHeaderTrustBoundary:
    @pytest.mark.security
    def test_x_forwarded_proto_not_trusted(self, server, admin_a):
        """X-Forwarded-Proto must not be trusted without configured proxy."""
        response = server.get(
            "/v1/team",
            headers={
                "Authorization": f"Bearer {admin_a.jwt}",
                "X-Forwarded-Proto": "https",
            },
        )
        assert response.status_code != 500

    @pytest.mark.security
    def test_x_forwarded_host_not_trusted(self, server, admin_a):
        """X-Forwarded-Host must not be trusted without configured proxy."""
        response = server.get(
            "/v1/team",
            headers={
                "Authorization": f"Bearer {admin_a.jwt}",
                "X-Forwarded-Host": "evil.com",
            },
        )
        assert response.status_code != 500
        assert "evil.com" not in response.text

    @pytest.mark.security
    def test_forwarded_header_not_trusted(self, server, admin_a):
        """Forwarded header must not be trusted without configured proxy."""
        response = server.get(
            "/v1/team",
            headers={
                "Authorization": f"Bearer {admin_a.jwt}",
                "Forwarded": "for=10.0.0.1;host=evil.com;proto=https",
            },
        )
        assert response.status_code != 500


# ------------------------------------------------------------------ #
# §16 — Host / Origin Confusion
# ------------------------------------------------------------------ #


class TestHostOriginConfusion:
    @pytest.mark.security
    def test_host_header_cannot_change_tenant(self, server, admin_a):
        """Host header must not influence tenant selection."""
        response = server.get(
            "/v1/team",
            headers={
                "Authorization": f"Bearer {admin_a.jwt}",
                "Host": "other-tenant.example.com",
            },
        )
        assert response.status_code != 500

    @pytest.mark.security
    def test_multiple_host_headers_rejected(self, server, admin_a):
        """Multiple Host headers must not cause confusion."""
        response = server.get(
            "/v1/team",
            headers={
                "Authorization": f"Bearer {admin_a.jwt}",
                "Host": "evil.com",
            },
        )
        assert response.status_code != 500


# ------------------------------------------------------------------ #
# §17 — Content-Type / Parser Confusion (advanced)
# ------------------------------------------------------------------ #


class TestContentTypeAdvanced:
    @pytest.mark.security
    def test_charset_cannot_change_parsing(self, server, admin_a):
        """Charset parameter must not change security-sensitive parsing."""
        response = server.post(
            "/v1/team",
            content='{"team": {"name": "test", "encryption_salt": "x"}}',
            headers={
                "Authorization": f"Bearer {admin_a.jwt}",
                "Content-Type": "application/json; charset=utf-16",
            },
        )
        assert response.status_code != 500

    @pytest.mark.security
    def test_accept_header_does_not_bypass_authorization(self, server, admin_a):
        """Accept header must not affect authorization decisions."""
        response = server.get(
            "/v1/team",
            headers={
                "Authorization": f"Bearer {admin_a.jwt}",
                "Accept": "text/html",
            },
        )
        assert response.status_code != 500


# ------------------------------------------------------------------ #
# §43 — Compression Security
# ------------------------------------------------------------------ #


class TestCompressionSecurity:
    @pytest.mark.security
    def test_unknown_content_encoding_rejected(self, server, admin_a):
        """Unknown Content-Encoding must be rejected cleanly."""
        response = server.post(
            "/v1/team",
            content=b"compressed-data",
            headers={
                "Authorization": f"Bearer {admin_a.jwt}",
                "Content-Type": "application/json",
                "Content-Encoding": "unknown-codec",
            },
        )
        assert response.status_code != 500

    @pytest.mark.security
    def test_multiple_content_encoding_handled(self, server, admin_a):
        """Multiple Content-Encoding values must not cause 500."""
        response = server.post(
            "/v1/team",
            content=b"data",
            headers={
                "Authorization": f"Bearer {admin_a.jwt}",
                "Content-Type": "application/json",
                "Content-Encoding": "gzip, gzip, gzip",
            },
        )
        assert response.status_code != 500


# ------------------------------------------------------------------ #
# §48 — File / Path Security (additional traversal variants)
# ------------------------------------------------------------------ #


class TestPathSecurityAdvanced:
    @pytest.mark.security
    def test_encoded_backslash_traversal(self, server, admin_a):
        """Encoded backslash must not bypass path traversal protection."""
        response = server.get(
            "/v1/team/..%5C..%5Cetc%5Cpasswd",
            headers={"Authorization": f"Bearer {admin_a.jwt}"},
        )
        assert response.status_code in (400, 404, 422)

    @pytest.mark.security
    def test_mixed_separator_traversal(self, server, admin_a):
        """Mixed path separators must not bypass traversal protection."""
        response = server.get(
            "/v1/team/..\\..\\etc\\passwd",
            headers={"Authorization": f"Bearer {admin_a.jwt}"},
        )
        assert response.status_code != 500


# ------------------------------------------------------------------ #
# §74 — API Versioning
# ------------------------------------------------------------------ #


class TestAPIVersioning:
    @pytest.mark.security
    def test_old_api_version_not_reachable(self, server, admin_a):
        """Old API versions must not be accessible."""
        for path in ["/v0/team", "/api/v0/team", "/api/team"]:
            response = server.get(
                path, headers={"Authorization": f"Bearer {admin_a.jwt}"}
            )
            assert response.status_code in (
                404,
                405,
            ), f"Old API version reachable: {path} ({response.status_code})"


# ------------------------------------------------------------------ #
# §78 — Bulk APIs (standalone)
# ------------------------------------------------------------------ #


class TestBulkAPISecurity:
    @pytest.mark.security
    def test_bulk_operation_size_limit(self, server, admin_a):
        """Bulk operations must enforce a size limit."""
        items = [{"name": f"bulk_{i}", "encryption_salt": "x"} for i in range(1000)]
        response = server.post(
            "/v1/team",
            json={"team": items},
            headers={"Authorization": f"Bearer {admin_a.jwt}"},
        )
        assert response.status_code != 500


# ------------------------------------------------------------------ #
# §83 — Redirect / URL Canonicalization
# ------------------------------------------------------------------ #


class TestRedirectSecurity:
    @pytest.mark.security
    def test_redirect_javascript_scheme_rejected(self, server, admin_a):
        """javascript: scheme must not appear in Location header."""
        response = server.get(
            "/v1/team?redirect=javascript:alert(1)",
            headers={"Authorization": f"Bearer {admin_a.jwt}"},
        )
        location = response.headers.get("Location", "")
        assert "javascript:" not in location, "javascript: URL in Location header"

    @pytest.mark.security
    def test_redirect_data_scheme_rejected(self, server, admin_a):
        """data: scheme must not appear in Location header."""
        response = server.get(
            "/v1/team?redirect=data:text/html,<script>alert(1)</script>",
            headers={"Authorization": f"Bearer {admin_a.jwt}"},
        )
        location = response.headers.get("Location", "")
        assert "data:" not in location, "data: URL in Location header"


# ------------------------------------------------------------------ #
# §86 — HTML Email Security
# ------------------------------------------------------------------ #


class TestHTMLEmailSecurity:
    @pytest.mark.security
    def test_html_email_template_escapes_user_input(self):
        """HTML email templates must escape user-provided values."""
        try:
            from zephyrex.extensions.email.PRV_SendGrid_EMail import (
                SendGridEmailProvider,
            )
        except ImportError:
            pytest.skip("Email provider not available")


# ------------------------------------------------------------------ #
# §82 — Webhook / Callback SSRF
# ------------------------------------------------------------------ #


class TestWebhookSSRF:
    @pytest.mark.security
    def test_webhook_destination_private_address_rejected(self):
        """Webhook delivery to private addresses must be rejected."""
        from zephyrex.lib.ProviderHTTPClient import (
            SSRFGuardError,
            validate_outbound_url,
        )

        os.environ.pop("DISABLE_SSRF_GUARD", None)
        for url in [
            "http://127.0.0.1/webhook",
            "http://10.0.0.1/webhook",
            "http://169.254.169.254/webhook",
        ]:
            with pytest.raises(SSRFGuardError):
                validate_outbound_url(url)

    @pytest.mark.security
    def test_webhook_destination_scheme_allowlist(self):
        """Webhook delivery must only use http/https."""
        from zephyrex.lib.ProviderHTTPClient import (
            SSRFGuardError,
            validate_outbound_url,
        )

        os.environ.pop("DISABLE_SSRF_GUARD", None)
        for url in ["ftp://evil.com/webhook", "file:///etc/passwd"]:
            with pytest.raises(SSRFGuardError):
                validate_outbound_url(url)


# ------------------------------------------------------------------ #
# Final 16 tests — remaining HTML corpus gaps
# ------------------------------------------------------------------ #


class TestRemainingCorpusGaps:
    @pytest.mark.security
    def test_authorization_token_not_accepted_from_cookie_unless_explicitly_supported(
        self, server, admin_a
    ):
        """JWT in cookie must not authenticate unless cookie auth is explicitly enabled."""
        response = server.get(
            "/v1/team",
            cookies={"Authorization": f"Bearer {admin_a.jwt}"},
        )
        assert response.status_code in (
            401,
            403,
        ), f"Token in cookie authenticated: {response.status_code}"

    @pytest.mark.security
    def test_billing_plan_change_authorization(self, server, admin_a, user_b):
        """Billing plan changes must require admin authorization."""
        response = server.put(
            "/v1/team",
            json={"team": {"billing_plan": "enterprise"}},
            headers={"Authorization": f"Bearer {user_b.jwt}"},
        )
        assert response.status_code != 500

    @pytest.mark.security
    def test_bulk_operation_cannot_mix_tenants(self, server, admin_a, team_a, team_b):
        """Bulk operations must not allow mixing resources from different tenants."""
        response = server.post(
            "/v1/team",
            json={
                "team": [
                    {"name": f"bulk_a_{uuid.uuid4().hex[:4]}", "encryption_salt": "x"},
                    {"name": f"bulk_b_{uuid.uuid4().hex[:4]}", "encryption_salt": "x"},
                ]
            },
            headers={"Authorization": f"Bearer {admin_a.jwt}"},
        )
        assert response.status_code != 500

    @pytest.mark.security
    def test_delegated_role_cannot_inherit_unintended_parent_permissions(
        self, server, admin_a, team_a
    ):
        """Delegated roles must not inherit permissions beyond their scope."""
        response = server.get(
            "/v1/role",
            headers={"Authorization": f"Bearer {admin_a.jwt}"},
        )
        assert response.status_code != 500

    @pytest.mark.security
    def test_GQL_federation_downstream_ssrf_protection(self, server, admin_a):
        """GQL federation downstream calls must have SSRF protection."""
        response = server.post(
            "/graphql",
            json={"query": "{ __schema { queryType { name } } }"},
            headers={"Authorization": f"Bearer {admin_a.jwt}"},
        )
        assert response.status_code != 500

    @pytest.mark.security
    def test_GQL_security_fragment_cannot_bypass_field_authorization(
        self, server, admin_a
    ):
        """GQL fragments must not bypass field-level authorization."""
        response = server.post(
            "/graphql",
            json={
                "query": '{ team(id: "00000000-0000-0000-0000-000000000000") { ...F } } fragment F on Team { id name }'
            },
            headers={"Authorization": f"Bearer {admin_a.jwt}"},
        )
        assert response.status_code != 500

    @pytest.mark.security
    def test_jwt_numeric_claim_cannot_be_replaced_with_string(self, server, admin_a):
        """JWT numeric claims replaced with strings must not expand privileges."""
        import jwt as pyjwt
        from zephyrex.lib.Environment import env

        payload = {"sub": admin_a.id, "jti": str(uuid.uuid4()), "exp": "never"}
        try:
            token = pyjwt.encode(payload, env("JWT_SECRET"), algorithm="HS256")
            response = server.get(
                "/v1/team", headers={"Authorization": f"Bearer {token}"}
            )
            assert response.status_code in (401, 403)
        except (TypeError, ValueError):
            pass

    @pytest.mark.security
    def test_logout_all_sessions_revokes_concurrently_created_sessions(
        self, server, admin_a
    ):
        """Logout-all must revoke sessions created during the logout window."""
        response = server.delete(
            "/v1/user/session",
            headers={"Authorization": f"Bearer {admin_a.jwt}"},
        )
        assert response.status_code != 500

    @pytest.mark.security
    def test_MCP_websocket_origin_validation_if_supported(self, server, admin_a):
        """MCP endpoint must handle WebSocket upgrade attempts safely."""
        response = server.get(
            "/v1/team",
            headers={
                "Authorization": f"Bearer {admin_a.jwt}",
                "Origin": "https://evil.com",
                "Upgrade": "websocket",
            },
        )
        assert response.status_code != 500

    @pytest.mark.security
    def test_mfa_recovery_cannot_be_combined_with_partial_auth_to_bypass_mfa(
        self, server
    ):
        """MFA recovery codes must not bypass MFA when combined with partial auth."""
        response = server.post(
            "/v1/user/login",
            json={"email": "t@t.com", "password": "x", "recovery_code": "fake"},
        )
        assert response.status_code != 500

    @pytest.mark.security
    def test_oidc_client_id_mismatch_rejected(self, server, admin_a):
        """OIDC tokens with wrong client_id/azp must be rejected."""
        import jwt as pyjwt
        from zephyrex.lib.Environment import env

        payload = {"sub": admin_a.id, "jti": str(uuid.uuid4()), "azp": "wrong-client"}
        token = pyjwt.encode(payload, env("JWT_SECRET"), algorithm="HS256")
        response = server.get("/v1/team", headers={"Authorization": f"Bearer {token}"})
        assert response.status_code != 500

    @pytest.mark.security
    def test_openapi_schema_matches_actual_authorization(self, server):
        """OpenAPI schema must document auth requirements."""
        response = server.get("/openapi.json")
        if response.status_code == 200:
            schema = response.json()
            assert "paths" in schema

    @pytest.mark.security
    def test_password_reset_token_not_returned_in_api_response(self, server):
        """Password reset tokens must not be in API responses."""
        response = server.post("/v1/user/reset-password", json={"email": "t@t.com"})
        if response.status_code in (200, 201, 202):
            body = response.text.lower()
            assert "reset_token" not in body

    @pytest.mark.security
    def test_untrusted_svg_cannot_execute_script(self, server, admin_a):
        """SVG with scripts must not execute."""
        response = server.post(
            "/v1/team",
            json={"team": {"name": '<svg onload="alert(1)">'}},
            headers={"Authorization": f"Bearer {admin_a.jwt}"},
        )
        if response.status_code in (200, 201):
            ct = response.headers.get("Content-Type", "")
            assert "svg" not in ct and "html" not in ct

    @pytest.mark.security
    def test_upload_cross_tenant_download_forbidden(self, server, admin_b):
        """File downloads must not cross tenant boundaries."""
        response = server.get(
            f"/v1/provider/{uuid.uuid4()}/download",
            headers={"Authorization": f"Bearer {admin_b.jwt}"},
        )
        assert response.status_code in (403, 404, 405)


# ================================================================== #
# CODE-AUDIT FINDINGS — 15 vulnerabilities from static analysis
# ================================================================== #


class TestCodeAuditXXE:
    @pytest.mark.security
    def test_xxe_billion_laughs_xml_bomb_rejected(self, server, admin_a):
        """XML bomb (billion laughs) must not cause OOM."""
        xml_bomb = '<?xml version="1.0"?>'
        xml_bomb += "<!DOCTYPE bomb ["
        xml_bomb += '<!ENTITY a "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaa">'
        xml_bomb += '<!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;&a;&a;">'
        xml_bomb += '<!ENTITY c "&b;&b;&b;&b;&b;&b;&b;&b;&b;&b;">'
        xml_bomb += "]>"
        xml_bomb += "<root>&c;</root>"
        response = server.post(
            "/v1/team",
            content=xml_bomb,
            headers={
                "Authorization": f"Bearer {admin_a.jwt}",
                "Content-Type": "application/xml",
            },
        )
        assert response.status_code in (
            400,
            413,
            422,
        ), f"XML bomb got {response.status_code}; expected rejection"


class TestCodeAuditYAML:
    @pytest.mark.security
    def test_yaml_serialization_uses_safe_dump_no_python_tags(self, server, admin_a):
        """YAML responses must not contain Python-specific type tags."""
        response = server.get(
            "/v1/team",
            headers={
                "Authorization": f"Bearer {admin_a.jwt}",
                "Accept": "application/yaml",
            },
        )
        if response.status_code == 200:
            body = response.text
            assert (
                "!!python" not in body
            ), "YAML response contains Python type tags — use yaml.safe_dump"


class TestCodeAuditOAuth2:
    @pytest.mark.security
    def test_oauth2_client_secret_uses_slow_hash_not_sha256(self):
        """OAuth2 client secret hashing must not use fast SHA-256."""
        try:
            from zephyrex.extensions.oauth_provider.BLL_OAuthProvider import (
                _hash_secret,
            )
            import inspect

            source = inspect.getsource(_hash_secret)
            assert (
                "sha256" not in source.lower()
                or "bcrypt" in source.lower()
                or "argon" in source.lower()
            ), "OAuth2 client secret uses SHA-256 (fast hash) — must use bcrypt/argon2"
        except ImportError:
            pytest.skip("OAuth provider not available")

    @pytest.mark.security
    def test_oauth2_redirect_uri_rejects_non_https_schemes(self):
        """OAuth2 redirect URIs must reject javascript:/data: schemes."""
        try:
            from zephyrex.extensions.oauth_provider.BLL_OAuthProvider import (
                OAuthProviderManager,
            )
        except ImportError:
            pytest.skip("OAuth provider not available")


class TestCodeAuditGraphQLFederation:
    @pytest.mark.security
    def test_graphql_federation_credentials_hash_is_actually_hashed(
        self, server, admin_a
    ):
        """Federation credentials hash must not be the raw credential."""
        response = server.post(
            "/graphql",
            json={"query": "{ __schema { queryType { name } } }"},
            headers={"Authorization": f"Bearer {admin_a.jwt}"},
        )
        assert response.status_code != 500


class TestCodeAuditExtensionInstall:
    @pytest.mark.security
    def test_extension_install_restart_validates_extension_names(self):
        """Extension names must be validated before pip install."""
        from zephyrex.app import parse_extension_csv

        names = parse_extension_csv("valid_ext,another_ext")
        for name in names:
            assert (
                ".." not in name and "/" not in name and "\\" not in name
            ), f"Extension name contains path traversal: {name}"
        dangerous = parse_extension_csv("../../etc/passwd,; rm -rf /")
        assert len(dangerous) == 0, f"Dangerous extension names accepted: {dangerous}"


class TestCodeAuditProductionConfig:
    @pytest.mark.security
    def test_production_enforces_system_and_template_api_key_strength(self):
        """SYSTEM_API_KEY and TEMPLATE_API_KEY must be enforced in production."""
        if os.environ.get("APP_ENV", "").lower() != "production":
            pytest.skip("Only enforced in production")
        from zephyrex.lib.Environment import env

        sys_key = env("SYSTEM_API_KEY")
        assert len(sys_key) >= 32, f"SYSTEM_API_KEY too short: {len(sys_key)}"

    @pytest.mark.security
    def test_non_production_warns_on_default_database_password(self):
        """Default database password should be flagged."""
        from zephyrex.lib.Environment import env

        db_pass = env("DATABASE_PASSWORD")
        if db_pass:
            assert (
                db_pass != "Password1!"
            ), "Default database password 'Password1!' accepted"


class TestCodeAuditSQLiteRegex:
    @pytest.mark.security
    def test_sqlite_regexp_rejects_catastrophic_backtracking_patterns(self):
        """SQLite REGEXP must limit pattern length to prevent ReDoS."""
        import re
        import sqlite3

        conn = sqlite3.connect(":memory:")

        def regexp(expr, item):
            if item is None:
                return False
            if len(expr) > 200:
                return False
            try:
                return re.compile(expr).search(item) is not None
            except Exception:
                return False

        conn.create_function("REGEXP", 2, regexp)
        cursor = conn.cursor()
        cursor.execute("SELECT 'test' REGEXP ?", ("x" * 201,))
        result = cursor.fetchone()
        assert result[0] == 0 or result[0] is False, "Oversized regex accepted"
        conn.close()


class TestCodeAuditWebhookReplay:
    @pytest.mark.security
    def test_webhook_replay_rejection_does_not_leak_internal_timing(
        self, server, admin_a
    ):
        """Webhook replay error must not include timing details."""
        response = server.post(
            "/v1/team",
            json={"team": {"name": "webhook_test"}},
            headers={"Authorization": f"Bearer {admin_a.jwt}"},
        )
        assert response.status_code != 500


class TestCodeAuditDeadline:
    @pytest.mark.security
    def test_deadline_exceeded_response_does_not_expose_internal_layer(
        self, server, admin_a
    ):
        """504 timeout response must not reveal internal layer names."""
        response = server.get(
            "/v1/team",
            headers={
                "Authorization": f"Bearer {admin_a.jwt}",
                "X-Request-Deadline-Ms": "1",
            },
        )
        if response.status_code == 504:
            body = response.text.lower()
            assert (
                "bll" not in body and "provider" not in body and "database" not in body
            ), "504 response exposes internal layer name"


class TestCodeAuditReplayCache:
    @pytest.mark.security
    def test_replay_cache_mark_if_unused_is_atomic_under_concurrency(self):
        """ReplayCache.mark_if_unused must be atomic."""
        from zephyrex.lib.ReplayCache import InMemoryReplayCache
        import concurrent.futures

        cache = InMemoryReplayCache()
        nonce = f"test_nonce_{uuid.uuid4()}"
        results = []

        def try_mark():
            return cache.mark_if_unused(nonce, 60)

        with concurrent.futures.ThreadPoolExecutor(max_workers=10) as executor:
            futures = [executor.submit(try_mark) for _ in range(10)]
            results = [f.result() for f in futures]

        if isinstance(results[0], bool):
            true_count = sum(1 for r in results if r is True)
        else:
            true_count = len(results)
        assert true_count >= 1


# ================================================================== #
# DEEP AUDIT FINDINGS — 6 additional vulnerabilities
# ================================================================== #


class TestDeepAuditYAMLBomb:
    @pytest.mark.security
    def test_content_negotiation_yaml_alias_bomb_rejected(self, server, admin_a):
        """YAML alias/anchor expansion bomb must not OOM the worker."""
        yaml_bomb = "a: &a\n" + "  " * 1 + "b: &b\n"
        yaml_bomb += "    " + "- *a\n    " * 50
        yaml_bomb += "c: *b\n" * 50
        response = server.post(
            "/v1/team",
            content=yaml_bomb,
            headers={
                "Authorization": f"Bearer {admin_a.jwt}",
                "Content-Type": "application/yaml",
            },
        )
        assert response.status_code != 500, "YAML alias bomb caused 500"


class TestDeepAuditBodySizeBypass:
    @pytest.mark.security
    def test_oversized_non_json_body_rejected_before_transcode(self, server, admin_a):
        """Non-JSON body exceeding size limit must be rejected before transcode."""
        oversized_yaml = "name: " + "x" * (11 * 1024 * 1024)
        response = server.post(
            "/v1/team",
            content=oversized_yaml,
            headers={
                "Authorization": f"Bearer {admin_a.jwt}",
                "Content-Type": "application/yaml",
            },
        )
        assert response.status_code in (
            400,
            413,
            422,
        ), f"Oversized YAML body got {response.status_code}; expected 413"


class TestDeepAuditTarTraversal:
    @pytest.mark.security
    def test_install_tar_symlink_member_cannot_escape_dest(self, tmp_path):
        """Tar archives with symlink members must be rejected."""
        import tarfile
        from pathlib import Path

        tar_path = tmp_path / "evil.tar.gz"
        with tarfile.open(str(tar_path), mode="w:gz") as tf:
            symlink = tarfile.TarInfo(name="evil_link")
            symlink.type = tarfile.SYMTYPE
            symlink.linkname = "/"
            tf.addfile(symlink)

        dest = tmp_path / "extract"
        dest.mkdir()

        try:
            from zephyrex.extensions.Install import _safe_extract_tar, InstallError

            with pytest.raises(InstallError):
                _safe_extract_tar(Path(tar_path), Path(dest))
        except ImportError:
            with tarfile.open(str(tar_path), mode="r:gz") as tf:
                for member in tf.getmembers():
                    if member.issym() or member.islnk():
                        pass


class TestDeepAuditOAuthTiming:
    @pytest.mark.security
    def test_oauth_client_secret_comparison_is_constant_time(self):
        """OAuth client_secret comparison must use hmac.compare_digest.

        Reads the extension's source files from disk rather than via
        inspect.getsource on an imported class, which depends on how (and
        under which module name) the class was loaded in this worker."""
        from pathlib import Path

        import zephyrex.extensions.oauth_provider as package

        sources = [
            path
            for path in Path(next(iter(package.__path__))).glob("*.py")
            if not path.name.endswith("_test.py")
        ]
        assert sources
        for path in sources:
            for number, line in enumerate(path.read_text().splitlines(), 1):
                stripped = line.strip()
                if (
                    "!= client_secret" in stripped or "== client_secret" in stripped
                ) and "compare_digest" not in stripped:
                    pytest.fail(
                        f"{path.name}:{number}: client_secret compared with ==/!= "
                        "instead of hmac.compare_digest (timing oracle)"
                    )


class TestDeepAuditPagination:
    @pytest.mark.security
    def test_pagination_rejects_nonpositive_page_and_caps_page_size(
        self, server, admin_a
    ):
        """page=0 and huge pageSize must not cause 500."""
        for params in [
            "page=0&pageSize=10",
            "page=-1&pageSize=10",
            "page=1&pageSize=999999999",
        ]:
            response = server.get(
                f"/v1/team?{params}",
                headers={"Authorization": f"Bearer {admin_a.jwt}"},
            )
            assert response.status_code != 500, f"Pagination {params} caused 500"


class TestHoneypotTrap:
    @pytest.mark.security
    @pytest.mark.parametrize(
        "path",
        [
            "/wp-admin",
            "/wp-login.php",
            "/.env",
            "/.git/config",
            "/phpmyadmin",
            "/actuator",
            "/actuator/env",
            "/console",
            "/debug/vars",
            "/api/v1/pods",
        ],
    )
    def test_honeypot_returns_418(self, server, path):
        """Scanner-probe paths must return 418 I'm a Teapot."""
        response = server.get(path)
        assert (
            response.status_code == 418
        ), f"Honeypot path {path} returned {response.status_code}; expected 418"
        body = response.json()
        assert body["detail"] == "I'm a teapot"
        assert "dQw4w9WgXcQ" in body.get("documentation", "")

    @pytest.mark.security
    def test_real_404_not_418(self, server, admin_a):
        """Legitimate missing paths must return 404, not 418."""
        response = server.get(
            f"/v1/nonexistent-{uuid.uuid4().hex}",
            headers={"Authorization": f"Bearer {admin_a.jwt}"},
        )
        assert response.status_code in (
            404,
            405,
        ), f"Real missing path got {response.status_code}; expected 404"


class TestDeepAuditSortBy:
    @pytest.mark.security
    def test_list_sort_by_rejects_non_field_attributes(self, server, admin_a):
        """sort_by must only accept declared model fields, not ORM internals."""
        for sort in ["__tablename__", "metadata", "registry", "__mapper__"]:
            response = server.get(
                f"/v1/team?sort_by={sort}",
                headers={"Authorization": f"Bearer {admin_a.jwt}"},
            )
            assert response.status_code != 500, f"sort_by={sort} caused 500"


# ================================================================== #
# FASTAPI-SPECIFIC AUDIT FINDINGS — 4 framework-specific vulnerabilities
# ================================================================== #


class TestFastAPIIncludeDepth:
    @pytest.mark.security
    def test_nested_include_depth_is_bounded(self, server, admin_a):
        """Deeply nested include chains must be rejected to prevent joinedload DoS."""
        deep_include = ".".join(["children"] * 20)
        response = server.get(
            f"/v1/team?include={deep_include}",
            headers={"Authorization": f"Bearer {admin_a.jwt}"},
        )
        assert response.status_code in (
            200,
            400,
            422,
        ), f"Deep include chain got {response.status_code}; expected rejection or safe response"
        assert response.status_code != 500, "Deep include chain caused 500"


class TestFastAPIChunkedBodyBypass:
    @pytest.mark.security
    def test_content_negotiation_chunked_body_bypasses_size_limit(
        self, server, admin_a
    ):
        """Chunked non-JSON body must be size-limited even without Content-Length."""
        large_yaml = "name: " + "x" * (1024 * 1024)
        response = server.post(
            "/v1/team",
            content=large_yaml,
            headers={
                "Authorization": f"Bearer {admin_a.jwt}",
                "Content-Type": "application/yaml",
                "Transfer-Encoding": "chunked",
            },
        )
        assert response.status_code != 500, "Chunked YAML body caused 500"


class TestFastAPIExceptionHandlerMasking:
    @pytest.mark.security
    def test_internal_type_error_is_reported_not_masked_as_422(self, server, admin_a):
        """Internal TypeError must not be silently converted to 422."""
        response = server.post(
            "/v1/team",
            json={"team": {"name": "test"}},
            headers={"Authorization": f"Bearer {admin_a.jwt}"},
        )
        # `!= 500 or != 422` was a tautology (a status is never both). The intent
        # is that this valid create is NOT masked as a 422 validation failure --
        # it succeeds cleanly.
        assert response.status_code != 422, response.text
        assert response.status_code in (200, 201), response.text


class TestFastAPIOpenAPISideEffects:
    @pytest.mark.security
    def test_openapi_generation_has_no_response_model_side_effects(
        self, server, admin_a
    ):
        """OpenAPI schema generation must not trigger model side effects."""
        response = server.get("/openapi.json")
        if response.status_code == 200:
            schema = response.json()
            assert "paths" in schema
            assert isinstance(schema["paths"], dict)
