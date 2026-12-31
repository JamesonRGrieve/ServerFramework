# SPDX-License-Identifier: AGPL-3.0-or-later
"""One environment name for every gate (security audit, 2026-12-04).

``AppSettings`` (the fail-closed secrets gate) and ``resolve_environment``
(docs, CORS, GraphiQL, live credentials, federation, plaintext secrets) used
to resolve ``ENVIRONMENT``/``APP_ENV`` separately: ``APP_ENV=prod`` enforced
production secrets while the runtime gates saw ``prod`` (not production), and
``ENVIRONMENT=local`` with ``APP_ENV=production`` left every runtime gate in
development. Worse, ``AppSettings`` generated development secrets before it
read the alias, so ``APP_ENV=prod`` with no secrets passed the production
gate."""

from __future__ import annotations

import os
import uuid
from pathlib import Path
from typing import Iterator, Optional

import pytest

from zephyrex.lib.Environment import (
    AppSettings,
    canonical_environment,
    graphql_developer_tools,
    is_production,
    is_production_like,
    refresh_settings,
    resolve_environment,
)

# (ENVIRONMENT, APP_ENV) -> the one name every gate must see.
CASES = [
    (None, None, "local"),
    ("", "", "local"),
    ("production", None, "production"),
    ("staging", None, "staging"),
    ("ci", None, "ci"),
    (None, "prod", "production"),
    (None, "production", "production"),
    (None, "PROD", "production"),
    (None, " staging ", "staging"),
    (None, "dev", "development"),
    (None, "ci", "ci"),
    ("local", "production", "production"),
    ("local", "prod", "production"),
    ("LOCAL", "prod", "production"),
    # ENVIRONMENT set to anything but its default wins over the alias.
    ("staging", "production", "staging"),
    ("development", "prod", "development"),
    ("production", "dev", "production"),
    # An alias that names no environment is ignored.
    (None, "nonsense", "local"),
    ("local", "test", "local"),
]

PRODUCTION_ALIASES = [
    pytest.param({"APP_ENV": "prod"}, id="APP_ENV=prod"),
    pytest.param(
        {"ENVIRONMENT": "local", "APP_ENV": "production"},
        id="ENVIRONMENT=local,APP_ENV=production",
    ),
]

SECURE = {
    "JWT_SECRET": "j" * 40,
    "ROOT_API_KEY": "r" * 40,
    "ALLOWED_DOMAINS": "app.example.com",
    "DATABASE_PASSWORD": "a-real-password",
    "DATABASE_SSL": "require",
    "APP_EXTENSIONS": "",
}


def _set(
    monkeypatch: pytest.MonkeyPatch, environment: Optional[str], app_env: Optional[str]
) -> None:
    for name, value in (("ENVIRONMENT", environment), ("APP_ENV", app_env)):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)


def _apply(monkeypatch: pytest.MonkeyPatch, values: dict) -> None:
    _set(monkeypatch, values.get("ENVIRONMENT"), values.get("APP_ENV"))


@pytest.mark.parametrize("environment, app_env, expected", CASES)
def test_canonical_environment(environment, app_env, expected):
    assert canonical_environment(environment, app_env) == expected


@pytest.mark.parametrize("environment, app_env, expected", CASES)
def test_resolve_environment_reads_the_same_rule(
    monkeypatch, environment, app_env, expected
):
    _set(monkeypatch, environment, app_env)
    assert resolve_environment() == expected


@pytest.mark.parametrize(
    "environment, app_env, expected",
    [
        case
        for case in CASES
        if case[0] in (None, "", "local", "LOCAL", "development", "ci")
    ],
)
def test_app_settings_and_the_runtime_gates_agree(
    monkeypatch, environment, app_env, expected
):
    """Every case AppSettings accepts outside production (a production name
    needs the secrets, below): its ENVIRONMENT is what the gates read."""
    data = {k: v for k, v in (("ENVIRONMENT", environment), ("APP_ENV", app_env)) if v}
    if data.get("ENVIRONMENT") == "LOCAL":
        pytest.skip("AppSettings' Literal refuses an upper-case ENVIRONMENT")
    data.update(SECURE)
    _set(monkeypatch, environment, app_env)
    assert (
        AppSettings.model_validate(data).ENVIRONMENT
        == resolve_environment()
        == expected
    )


@pytest.mark.parametrize("aliases", PRODUCTION_ALIASES)
def test_app_settings_names_an_alias_production(aliases):
    assert AppSettings.model_validate({**aliases, **SECURE}).ENVIRONMENT == "production"


@pytest.mark.parametrize("aliases", PRODUCTION_ALIASES)
@pytest.mark.parametrize("missing", ["JWT_SECRET", "ROOT_API_KEY"])
def test_an_aliased_production_without_its_secrets_is_refused(aliases, missing):
    """The development branch generated random secrets before the alias was
    read, and the production gate then passed with none configured."""
    data = {**aliases, **SECURE}
    del data[missing]
    with pytest.raises(ValueError, match="Insecure production configuration"):
        AppSettings.model_validate(data)


def test_a_development_environment_still_generates_its_secrets():
    s = AppSettings.model_validate({"APP_ENV": "dev"})
    assert s.ENVIRONMENT == "development"
    assert len(s.JWT_SECRET) >= 32
    assert s.ROOT_API_KEY not in ("", "n0ne")


# -- each runtime gate, under each production alias ------------------------


@pytest.mark.parametrize("aliases", PRODUCTION_ALIASES)
def test_is_production(monkeypatch, aliases):
    _apply(monkeypatch, aliases)
    assert is_production() is True
    assert is_production_like() is True


@pytest.mark.parametrize(
    "environment, expected",
    [
        ("production", True),
        ("staging", True),
        ("local", False),
        ("development", False),
        ("ci", False),
    ],
)
def test_is_production_like(monkeypatch, environment, expected):
    _set(monkeypatch, environment, None)
    assert is_production_like() is expected


def test_staging_by_alias_is_production_like(monkeypatch):
    _set(monkeypatch, "local", "staging")
    assert is_production_like() is True
    assert is_production() is False


@pytest.mark.parametrize("aliases", PRODUCTION_ALIASES)
def test_graphql_developer_tools_are_off(monkeypatch, aliases):
    monkeypatch.delenv("GRAPHQL_DEV_TOOLS", raising=False)
    _apply(monkeypatch, aliases)
    assert graphql_developer_tools() is False


@pytest.mark.parametrize("aliases", PRODUCTION_ALIASES)
def test_credentials_use_the_live_keys(monkeypatch, aliases):
    from zephyrex.lib.Credentials import _env_suffix_for

    _apply(monkeypatch, aliases)
    assert _env_suffix_for(None) == "_LIVE"


def test_staging_credentials_stay_on_the_test_keys(monkeypatch):
    from zephyrex.lib.Credentials import _env_suffix_for

    _set(monkeypatch, "staging", None)
    assert _env_suffix_for(None) == "_TEST"


@pytest.mark.parametrize("aliases", PRODUCTION_ALIASES)
@pytest.mark.parametrize(
    "url", ["http://upstream.example.com/graphql", "https://10.1.2.3/graphql"]
)
def test_federation_refuses_development_upstreams(monkeypatch, aliases, url):
    from zephyrex.extensions.federation.BLL_Federation_Bootstrap import (
        validate_upstream_url,
    )

    monkeypatch.delenv("FEDERATION_ALLOW_HTTP_UPSTREAMS", raising=False)
    monkeypatch.delenv("FEDERATION_ALLOW_PRIVATE_UPSTREAMS", raising=False)
    _apply(monkeypatch, aliases)
    with pytest.raises(ValueError):
        validate_upstream_url(url)


@pytest.mark.parametrize("aliases", PRODUCTION_ALIASES)
def test_plaintext_secrets_are_refused(monkeypatch, aliases):
    from zephyrex.lib.SecretEncryption import _plaintext_fallback_permitted

    monkeypatch.setenv("ALLOW_PLAINTEXT_SECRETS", "true")
    _apply(monkeypatch, aliases)
    assert _plaintext_fallback_permitted() is False


def test_plaintext_secrets_still_allowed_locally_on_opt_in(monkeypatch):
    from zephyrex.lib.SecretEncryption import _plaintext_fallback_permitted

    monkeypatch.setenv("ALLOW_PLAINTEXT_SECRETS", "true")
    _set(monkeypatch, None, None)
    assert _plaintext_fallback_permitted() is True


# -- the app's docs and CORS gates ------------------------------------------


@pytest.fixture
def production_app(
    request, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator:
    """Build a real app (no extensions) under the given aliases and the
    production secrets; the settings singleton is restored afterwards."""
    from zephyrex.lib.Paths import set_extensions_root
    from zephyrex.pydantic2.sqlalchemy import prepare_test_registry

    for name, value in SECURE.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "db"))
    monkeypatch.delenv("EXPOSE_DOCS", raising=False)

    def _build(aliases: dict, cors: str = ""):
        from zephyrex.testing.apps import build_for

        _apply(monkeypatch, aliases)
        if cors:
            monkeypatch.setenv("APP_CORS_ALLOWED_ORIGINS", cors)
        else:
            monkeypatch.delenv("APP_CORS_ALLOWED_ORIGINS", raising=False)
        refresh_settings()
        prepare_test_registry()
        return build_for(
            request, db_prefix=f"test.envgate.{uuid.uuid4().hex[:8]}", extensions=""
        )

    try:
        yield _build
    finally:
        monkeypatch.undo()
        refresh_settings()
        set_extensions_root(None)


@pytest.mark.parametrize("aliases", PRODUCTION_ALIASES)
def test_the_app_serves_no_openapi_docs(production_app, aliases):
    app = production_app(aliases, cors="https://app.example.com")
    assert app.openapi_url is None
    assert app.docs_url is None
    assert app.redoc_url is None


@pytest.mark.parametrize("aliases", PRODUCTION_ALIASES)
def test_the_app_refuses_to_boot_without_a_cors_allowlist(production_app, aliases):
    with pytest.raises((ValueError, RuntimeError), match="CORS"):
        production_app(aliases)


# Staging is held to production's gates: it is reachable and carries
# production's secrets (the gates once asked only is_production()).
STAGING_ALIASES = [
    pytest.param({"ENVIRONMENT": "staging"}, id="ENVIRONMENT=staging"),
    pytest.param(
        {"ENVIRONMENT": "local", "APP_ENV": "staging"},
        id="ENVIRONMENT=local,APP_ENV=staging",
    ),
]
PRODUCTION_LIKE_ALIASES = [*PRODUCTION_ALIASES, *STAGING_ALIASES]


@pytest.mark.parametrize("aliases", PRODUCTION_LIKE_ALIASES)
def test_docs_and_openapi_are_not_served(production_app, aliases):
    from fastapi.testclient import TestClient

    app = production_app(aliases, cors="https://app.example.com")
    client = TestClient(app)
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert client.get(path).status_code == 404, (aliases, path)


@pytest.mark.parametrize("aliases", STAGING_ALIASES)
def test_staging_has_no_wildcard_cors_fallback(production_app, aliases):
    with pytest.raises((ValueError, RuntimeError), match="CORS"):
        production_app(aliases)


@pytest.mark.parametrize("aliases", STAGING_ALIASES)
def test_staging_refuses_an_explicit_wildcard_origin(production_app, aliases):
    with pytest.raises((ValueError, RuntimeError), match="CORS"):
        production_app(aliases, cors="*")


def test_expose_docs_still_opts_staging_in(production_app, monkeypatch):
    from fastapi.testclient import TestClient

    monkeypatch.setenv("EXPOSE_DOCS", "true")
    app = production_app({"ENVIRONMENT": "staging"}, cors="https://app.example.com")
    assert TestClient(app).get("/openapi.json").status_code == 200


@pytest.mark.skipif(not os.path.isdir("/proc/self/fd"), reason="reads /proc")
def test_a_refused_boot_leaves_no_database_open(production_app):
    """instance() disposes the database of a boot that raises: the CORS
    refusal reaches the caller unchanged and no SQLite file stays open."""
    from zephyrex.testing import leaks

    before = leaks.open_sqlite_files()
    with pytest.raises((ValueError, RuntimeError), match="CORS"):
        production_app({"APP_ENV": "prod"})
    assert leaks.module_leaks(before) == {}


def test_a_refused_boot_leaves_nothing_registered(production_app):
    """A refused boot's GraphQL manager stayed subscribed to the process-wide
    contribution registry, which kept all the boot had built; and its
    registry must not be the attached one."""
    from zephyrex.pydantic2.registry import ModelRegistry
    from zephyrex.pydantic2.strawberry.contributions import (
        gql_contribution_registry,
    )

    subscribers = gql_contribution_registry()._rebuild_subscribers
    before, attached = list(subscribers), ModelRegistry.attached()
    with pytest.raises((ValueError, RuntimeError), match="CORS"):
        production_app({"APP_ENV": "prod"})
    assert subscribers == before
    assert ModelRegistry.attached() in (attached, None)


def test_a_failing_cleanup_does_not_hide_the_boot_error(monkeypatch):
    """The cleanup of a refused boot logs its own error and returns, so the
    boot's exception is the one the caller sees."""
    import zephyrex.app as app_module

    logged = []
    monkeypatch.setattr(
        app_module, "logger", type("L", (), {"error": staticmethod(logged.append)})
    )

    class Broken:
        def cleanup_thread(self):
            raise RuntimeError("cleanup broke")

    app_module._dispose_failed_boot(Broken())
    assert any("cleanup broke" in line for line in logged)
