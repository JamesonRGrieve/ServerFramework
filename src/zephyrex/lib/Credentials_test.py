# SPDX-License-Identifier: AGPL-3.0-or-later
"""Unit tests for the credential vault primitives (Item 32, Item 50)."""

from __future__ import annotations

import logging
import os
from typing import Iterator

import pytest

from zephyrex.lib.Credentials import (
    CredentialRef,
    RedactingFilter,
    Secret,
    SecretValue,
    _CACHE,
    _resolve_openbao,
    cache_bust_on_auth_rejection,
    clear_bad,
    invalidate,
    is_secret_setting,
    is_marked_bad,
    mark_bad,
    redact,
    register_secret,
    validate_environment_credentials,
)


@pytest.fixture(autouse=True)
def _reset_cache() -> Iterator[None]:
    _CACHE.reset()
    yield
    _CACHE.reset()


@pytest.fixture
def isolated_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[pytest.MonkeyPatch]:
    for k in list(os.environ.keys()):
        if k.startswith("CRED_TEST_") or k in ("APP_ENV", "FRAMEWORK_FERNET_KEY"):
            monkeypatch.delenv(k, raising=False)
    yield monkeypatch


@pytest.mark.unit
def test_secret_str_redacts_in_repr():
    s = Secret("supersecret")
    assert "supersecret" not in repr(s)
    assert "supersecret" not in str(s)
    assert s.get_secret_value() == "supersecret"


@pytest.mark.unit
def test_secret_value_generic_wrapper():
    s = SecretValue({"jwk": "key"})
    assert "jwk" not in repr(s)
    assert s.reveal() == {"jwk": "key"}
    assert s.get_secret_value() == {"jwk": "key"}


@pytest.mark.unit
def test_credential_ref_env_tier_test_suffix(isolated_env):
    isolated_env.setenv("APP_ENV", "development")
    isolated_env.setenv("CRED_TEST_API_KEY_TEST", "test-value")
    ref = CredentialRef(tier="env", path="CRED_TEST_API_KEY")
    assert ref.resolve() == "test-value"


@pytest.mark.unit
def test_credential_ref_env_tier_live_suffix(isolated_env):
    isolated_env.setenv("APP_ENV", "production")
    isolated_env.setenv("CRED_TEST_API_KEY_LIVE", "live-value")
    ref = CredentialRef(tier="env", path="CRED_TEST_API_KEY")
    assert ref.resolve() == "live-value"


@pytest.mark.unit
def test_credential_ref_env_tier_bare_fallback(isolated_env):
    isolated_env.setenv("APP_ENV", "development")
    isolated_env.setenv("CRED_TEST_API_KEY", "bare-value")
    ref = CredentialRef(tier="env", path="CRED_TEST_API_KEY")
    assert ref.resolve() == "bare-value"


@pytest.mark.unit
def test_credential_ref_unresolvable_raises(isolated_env):
    isolated_env.setenv("APP_ENV", "development")
    ref = CredentialRef(tier="env", path="DOES_NOT_EXIST_XYZ")
    with pytest.raises(RuntimeError):
        ref.resolve()


@pytest.mark.unit
def test_credential_ref_caches_value(isolated_env):
    isolated_env.setenv("APP_ENV", "development")
    isolated_env.setenv("CRED_TEST_API_KEY_TEST", "first")
    ref = CredentialRef(tier="env", path="CRED_TEST_API_KEY")
    assert ref.resolve() == "first"
    isolated_env.setenv("CRED_TEST_API_KEY_TEST", "second")
    # Cached, should still return first
    assert ref.resolve() == "first"
    invalidate(ref)
    assert ref.resolve() == "second"


@pytest.mark.unit
def test_mark_bad_blocks_resolution(isolated_env):
    isolated_env.setenv("APP_ENV", "development")
    isolated_env.setenv("CRED_TEST_API_KEY_TEST", "value")
    ref = CredentialRef(tier="env", path="CRED_TEST_API_KEY")
    ref.resolve()
    mark_bad(ref)
    assert is_marked_bad(ref)
    with pytest.raises(RuntimeError, match="marked bad"):
        ref.resolve()
    clear_bad(ref)
    assert not is_marked_bad(ref)


@pytest.mark.unit
def test_redact_replaces_registered_secrets():
    register_secret("abc123")
    assert redact("hello abc123 world") == "hello *** world"


@pytest.mark.unit
def test_redacting_filter_scrubs_log_record():
    register_secret("topsecret")
    rec = logging.LogRecord(
        name="x",
        level=logging.INFO,
        pathname="",
        lineno=0,
        msg="leaking topsecret here",
        args=(),
        exc_info=None,
    )
    f = RedactingFilter()
    assert f.filter(rec)
    assert "topsecret" not in rec.getMessage()


@pytest.mark.unit
def test_validate_environment_refuses_test_in_production(isolated_env):
    isolated_env.setenv("CRED_TEST_API_KEY_TEST", "test-only")
    ref = CredentialRef(tier="env", path="CRED_TEST_API_KEY")
    with pytest.raises(RuntimeError, match="_TEST_ credentials"):
        validate_environment_credentials("production", {"stripe": ref})


@pytest.mark.unit
def test_validate_environment_passes_with_live(isolated_env):
    isolated_env.setenv("CRED_TEST_API_KEY_LIVE", "live")
    ref = CredentialRef(tier="env", path="CRED_TEST_API_KEY")
    validate_environment_credentials("production", {"stripe": ref})


@pytest.mark.unit
def test_validate_environment_skips_non_production(isolated_env):
    isolated_env.setenv("CRED_TEST_API_KEY_TEST", "test")
    ref = CredentialRef(tier="env", path="CRED_TEST_API_KEY")
    validate_environment_credentials("development", {"stripe": ref})
    validate_environment_credentials("staging", {"stripe": ref})


@pytest.mark.unit
def test_cache_bust_on_auth_rejection_returns_new_value(isolated_env):
    """Re-resolved value differs -> credential rotated externally;
    return the new value and clear the bad marker."""
    isolated_env.setenv("APP_ENV", "development")
    isolated_env.setenv("CRED_TEST_API_KEY_TEST", "v1")
    ref = CredentialRef(tier="env", path="CRED_TEST_API_KEY")
    assert ref.resolve() == "v1"
    isolated_env.setenv("CRED_TEST_API_KEY_TEST", "v2")
    fresh = cache_bust_on_auth_rejection(ref)
    assert fresh == "v2"
    assert not is_marked_bad(ref)


@pytest.mark.unit
def test_cache_bust_on_auth_rejection_marks_bad_when_identical(isolated_env):
    """Re-resolved value equals cached -> source tier did NOT rotate;
    mark bad and raise so the rotation system advances."""
    isolated_env.setenv("APP_ENV", "development")
    isolated_env.setenv("CRED_TEST_API_KEY_TEST", "stale")
    ref = CredentialRef(tier="env", path="CRED_TEST_API_KEY")
    assert ref.resolve() == "stale"
    with pytest.raises(RuntimeError, match="re-resolved identical"):
        cache_bust_on_auth_rejection(ref)
    assert is_marked_bad(ref)


@pytest.mark.parametrize(
    "name",
    [
        "SENDGRID_API_KEY",
        "OPENBAO_SECRET_ID",
        "OPENBAO_TOKEN",
        "SMTP_PASSWORD",
        "SENTRY_DSN",
        "STRIPE_WEBHOOK_SIGNING_SECRET",
        "GOOGLE_PRIVATE_KEY",
        "TLS_CLIENT_CERT",
        "basic_auth_header",
    ],
)
def test_credential_setting_names_are_secret(name):
    assert is_secret_setting(name)


@pytest.mark.parametrize(
    "name", ["SENDGRID_FROM_EMAIL", "OPENBAO_ADDR", "OPENBAO_MOUNT_POINT", "REGION"]
)
def test_plain_setting_names_are_not_secret(name):
    assert not is_secret_setting(name)


@pytest.fixture
def no_openbao_env(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    for key in ("OPENBAO_ADDR", "VAULT_ADDR", "OPENBAO_TOKEN", "VAULT_TOKEN"):
        monkeypatch.delenv(key, raising=False)
    return monkeypatch


@pytest.mark.unit
def test_openbao_tier_falls_through_without_an_address(no_openbao_env):
    assert _resolve_openbao("app/api_key", None) is None


@pytest.mark.unit
def test_openbao_tier_falls_through_without_hvac(no_openbao_env):
    """An address with no hvac installed skips the tier; it used to raise
    RuntimeError from the client builder instead."""
    from zephyrex.extensions.secret_vault import PRV_OpenBao

    no_openbao_env.setenv("OPENBAO_ADDR", "http://127.0.0.1:8200")
    no_openbao_env.setattr(PRV_OpenBao, "_hvac_available", False)
    assert _resolve_openbao("app/api_key", None) is None


class _KV:
    def __init__(self, reads: list) -> None:
        self._reads = reads

    def read_secret_version(self, **kwargs):
        self._reads.append(kwargs)
        return {"data": {"data": {"value": "from-the-deployments-mount"}}}


class _Client:
    def __init__(self, reads: list) -> None:
        kv = type("KV", (), {"v2": _KV(reads)})()
        self.secrets = type("Secrets", (), {"kv": kv})()

    def is_authenticated(self) -> bool:
        return True


@pytest.fixture
def openbao(no_openbao_env):
    from zephyrex.extensions.secret_vault import PRV_OpenBao

    reads: list = []
    built: list = []

    def build(addr, token=None, namespace=None):
        built.append(addr)
        return _Client(reads)

    no_openbao_env.setenv("OPENBAO_ADDR", "http://bao.internal:8200")
    no_openbao_env.setenv("OPENBAO_TOKEN", "t")
    no_openbao_env.setenv("OPENBAO_MOUNT_POINT", "kv-apps")
    no_openbao_env.setattr(PRV_OpenBao, "_hvac_available", True)
    no_openbao_env.setattr(PRV_OpenBao, "_build_client", build)
    PRV_OpenBao._BONDED_CLIENTS.clear()
    yield reads, built
    PRV_OpenBao._BONDED_CLIENTS.clear()


@pytest.mark.unit
def test_openbao_tier_reads_at_the_deployments_mount(openbao):
    reads, _ = openbao
    assert _resolve_openbao("app/api_key", None) == "from-the-deployments-mount"
    assert [read["mount_point"] for read in reads] == ["kv-apps"]


@pytest.mark.unit
def test_openbao_tier_authenticates_once_not_per_lookup(openbao):
    reads, built = openbao
    for _ in range(3):
        _resolve_openbao("app/api_key", None)
    assert len(reads) == 3
    assert len(built) == 1
