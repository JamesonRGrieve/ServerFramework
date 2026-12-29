# SPDX-License-Identifier: AGPL-3.0-or-later
"""No client query names a write-only field (``Field(exclude=True)``).

Regression: a REST LIST took ``?<field>__sw=``, ``__eq``, ``__inc``... and
``sort_by=`` on any model field, write-only ones included. No response
carries the value, but the rows a filter returns answer it, so a stored
hash, digest or ciphertext was read out a prefix at a time (16 requests a
hex character), and a sort ordered rows by it. GraphQL never had the hole
(its types and filter inputs leave write-only fields out).

Now a filter, sort or projection on a write-only field is a 422 at the
REST LIST and POST /search routes, a bare ``?<field>=`` and a bare body
criterion included (which the query and Search models would have dropped
silently), and, for filters and sorts, in the manager
(``build_search_filters`` and the shared query), whatever reached it. No
``Search`` model, declared or generated, has one. Plain equality lookups by
the server itself still work.

The LIST case runs over every LIST route the app mounts whose model has a
write-only field, with every extension that declares one loaded."""

import importlib
import os
import tomllib
import uuid
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Set, Tuple, Type, cast, get_args

import pytest
from fastapi import HTTPException
from fastapi.routing import APIRoute, iter_route_contexts

from zephyrex.lib.Environment import env
from zephyrex.lib.WriteOnly import refuse_write_only, write_only_fields

EXTENSIONS_DIR = Path(__file__).resolve().parent.parent / "extensions"

# (module, model): every entity model with a write-only field.
WRITE_ONLY_MODELS: List[Tuple[str, str]] = [
    ("zephyrex.logic.BLL_Auth.user", "UserCredentialModel"),
    ("zephyrex.logic.BLL_Providers", "ProviderInstanceModel"),
    ("zephyrex.extensions.ai_agents.BLL_AI_Agents", "InvocationTriggerModel"),
    ("zephyrex.extensions.auth_api_keys.BLL_Auth_APIKeys", "APIKeyModel"),
    (
        "zephyrex.extensions.auth_device_pairing.BLL_Auth_DevicePairing",
        "DevicePairingRequestModel",
    ),
    ("zephyrex.extensions.auth_mfa.BLL_Auth_MFA", "MultifactorEmailCodeModel"),
    ("zephyrex.extensions.auth_mfa.BLL_Auth_MFA", "MultifactorMethodModel"),
    ("zephyrex.extensions.auth_mfa.BLL_Auth_MFA", "MultifactorRecoveryCodeModel"),
    (
        "zephyrex.extensions.auth_recovery_questions.BLL_Recovery_Questions",
        "UserRecoveryQuestionModel",
    ),
    ("zephyrex.extensions.auth_session.BLL_Session", "SessionModel"),
    ("zephyrex.extensions.calendar.BLL_Calendar", "CalendarAccountModel"),
    ("zephyrex.extensions.ldap_consumer.BLL_LDAPConsumer", "LdapDirectoryModel"),
    ("zephyrex.extensions.ldap_provider.BLL_LDAPProvider", "LdapServiceAccountModel"),
    ("zephyrex.extensions.oauth_consumer.BLL_OAuthConsumer", "OAuthIdentityModel"),
    ("zephyrex.extensions.oauth_consumer.BLL_OAuthConsumer", "OAuthLoginStateModel"),
    ("zephyrex.extensions.oauth_provider.BLL_OAuthProvider", "OauthClientModel"),
    (
        "zephyrex.extensions.oauth_provider.BLL_OAuthProvider",
        "OauthAuthorizationCodeModel",
    ),
    ("zephyrex.extensions.oauth_provider.BLL_OAuthProvider", "OauthTokenModel"),
    ("zephyrex.extensions.oauth_provider.BLL_OAuthProvider", "OauthSigningKeyModel"),
    ("zephyrex.extensions.radius_consumer.BLL_RADIUSConsumer", "RadiusServerModel"),
    (
        "zephyrex.extensions.radius_consumer.BLL_RADIUSConsumer",
        "RadiusChallengeModel",
    ),
    ("zephyrex.extensions.radius_provider.BLL_RADIUSProvider", "RadiusClientModel"),
    (
        "zephyrex.extensions.saml_consumer.BLL_SAMLConsumer",
        "SamlIdentityProviderModel",
    ),
    ("zephyrex.extensions.saml_consumer.BLL_SAMLConsumer", "SamlAuthnRequestModel"),
    ("zephyrex.extensions.scim_consumer.BLL_SCIMConsumer", "ScimConnectionModel"),
    (
        "zephyrex.extensions.webauthn_consumer.BLL_WebAuthnConsumer",
        "WebAuthnCeremonyModel",
    ),
    ("zephyrex.extensions.webhooks.BLL_WebhookDelivery", "WebhookSubscriptionModel"),
]

# Extensions loaded for the live cases: every one declaring a model above.
LOADED = sorted(
    {
        module.split(".")[2]
        for module, _ in WRITE_ONLY_MODELS
        if module.startswith("zephyrex.extensions.")
    }
)

# LIST routes the live case must reach (it proves it is not vacuous).
EXPECTED_LISTS = {
    "UserRecoveryQuestionModel",
    "SessionModel",
    "APIKeyModel",
    "WebhookSubscriptionModel",
}


def _model(module: str, name: str) -> Any:
    return getattr(importlib.import_module(module), name)


def _ids() -> List[str]:
    return [name for _, name in WRITE_ONLY_MODELS]


# -- The rule ------------------------------------------------------------------


@pytest.mark.parametrize("module,name", WRITE_ONLY_MODELS, ids=_ids())
def test_each_model_has_write_only_fields(module: str, name: str) -> None:
    assert write_only_fields(_model(module, name))


@pytest.mark.parametrize("module,name", WRITE_ONLY_MODELS, ids=_ids())
def test_no_search_model_declares_a_write_only_field(module: str, name: str) -> None:
    """POST /search takes the model's ``Search`` body: none may name a
    write-only field (``SessionModel.Search`` named ``session_key``)."""
    model = _model(module, name)
    search = getattr(model, "Search", None)
    declared = set(getattr(search, "model_fields", {}) or {})
    assert not declared & write_only_fields(model)


def _invalid_fields(refused: HTTPException) -> List[str]:
    """The fields a write-only refusal names (its detail is a dict)."""
    detail = cast(Dict[str, Any], refused.detail)
    named: List[str] = detail["invalid_fields"]
    return named


def test_refuse_write_only_names_the_fields() -> None:
    model = _model(*WRITE_ONLY_MODELS[0])
    with pytest.raises(HTTPException) as refused:
        refuse_write_only(model, ["password_hash", "id"], "filter")
    assert refused.value.status_code == 422
    assert _invalid_fields(refused.value) == ["password_hash"]
    refuse_write_only(model, ["id", "user_id"], "filter")  # readable: allowed
    refuse_write_only(None, ["anything"], "filter")


# -- Live: every LIST route, the manager, POST /search ---------------------------


def _with_dependencies(names: List[str]) -> List[str]:
    """``names`` and the extensions they need (not optional), from their
    manifests."""
    ordered: List[str] = []

    def add(name: str) -> None:
        if name in ordered:
            return
        ordered.append(name)
        manifest = EXTENSIONS_DIR / name / "manifest.toml"
        if not manifest.exists():
            return
        data = tomllib.loads(manifest.read_text())
        for dep in data.get("extension_dependencies", []):
            if not dep.get("optional", False):
                add(dep["name"])

    for name in names:
        add(name)
    return ordered


@pytest.fixture(scope="module")
def wide(request: Any) -> Iterator[Any]:
    from fastapi.testclient import TestClient

    from conftest import CORE_COMPANION_EXTENSIONS
    from zephyrex.pydantic2.sqlalchemy import prepare_test_registry
    from zephyrex.testing.apps import build_for

    prepare_test_registry()
    names = _with_dependencies(LOADED)
    names += [c for c in CORE_COMPANION_EXTENSIONS if c not in names]
    worker = os.environ.get("PYTEST_XDIST_WORKER", "")
    app = build_for(
        request, db_prefix=f"test.writeonly.{worker}", extensions=",".join(names)
    )
    yield TestClient(app)


def _registry(wide: Any) -> Any:
    return wide.app.state.model_registry


def _root(wide: Any) -> Dict[str, str]:
    from zephyrex.logic.BLL_Auth import UserManager

    token = UserManager.generate_jwt_token(
        user_id=env("ROOT_ID"),
        email="root@example.com",
        model_registry=_registry(wide),
    )
    return {"Authorization": f"Bearer {token}"}


def _root_for(wide: Any, model: Type[Any]) -> Dict[str, str]:
    """ROOT's credentials as ``model``'s routes take them: a route behind an
    API key (an LDAP directory) answers ROOT's JWT 403 before any filter is
    read, which would hide whether the filter is refused."""
    from zephyrex.pydantic2.fastapi import AuthType

    declared = {name: module for module, name in WRITE_ONLY_MODELS}
    module = declared.get(model.__name__)
    manager = (
        getattr(_model(module, model.__name__), "Manager", None) if module else None
    )
    if getattr(manager, "auth_type", None) == AuthType.API_KEY:
        return {"X-API-Key": env("ROOT_API_KEY")}
    return _root(wide)


def _generic_routes(wide: Any, method: str, handler: str) -> List[Tuple[str, APIRoute]]:
    """``(mounted path, route)`` for every generated ``handler`` route the app
    serves for ``method``. ``app.routes`` holds included routers, not their
    routes: walk them as FastAPI does, so the path carries every prefix."""
    found: List[Tuple[str, APIRoute]] = []
    for context in iter_route_contexts(wide.app.routes):
        route = context.original_route
        if not isinstance(route, APIRoute) or context.path is None:
            continue
        if method not in (context.methods or ()):
            continue
        if getattr(route.endpoint, "__name__", "") != handler:
            continue
        found.append((context.path, route))
    return found


def _listed_model(route: APIRoute) -> Optional[Type[Any]]:
    """The model a generic LIST route answers, from its response model."""
    plural = route.response_model
    for info in getattr(plural, "model_fields", {}).values():
        for arg in get_args(info.annotation) or ():
            inner = get_args(arg) or (arg,)
            for candidate in inner:
                if getattr(candidate, "model_fields", None):
                    return candidate  # type: ignore[no-any-return]
    return None


def _write_only_lists(wide: Any) -> List[Tuple[str, Type[Any], str]]:
    found = []
    for path, route in _generic_routes(wide, "GET", "list_resources"):
        model = _listed_model(route)
        if model is None:
            continue
        for field in sorted(write_only_fields(model)):
            found.append((path, model, field))
    return found


def _concrete(path: str) -> str:
    """``path`` with each ``{param}`` filled in (the refusal comes first)."""
    while "{" in path:
        start, end = path.index("{"), path.index("}")
        path = path[:start] + str(uuid.uuid4()) + path[end + 1 :]
    return path


@pytest.mark.security
def test_no_list_route_filters_sorts_or_projects_a_write_only_field(wide) -> None:
    lists = _write_only_lists(wide)
    reached = {model.__name__ for _, model, _ in lists}
    assert EXPECTED_LISTS <= reached, sorted(reached)

    allowed: List[str] = []
    for path, model, field in lists:
        headers = _root_for(wide, model)
        url = _concrete(path)
        for params in (
            {field: "a"},  # bare equality: refused, not silently dropped
            {f"{field}__sw": "a"},
            {f"{field}__eq": "a"},
            {f"{field}__inc": "a"},
            {f"{field}__gt": "a"},
            {"sort_by": field},
            {"fields": field},
        ):
            response = wide.get(url, params=params, headers=headers)
            detail = response.json().get("detail") if response.content else None
            if response.status_code != 422 or not (
                isinstance(detail, dict) and field in detail.get("invalid_fields", [])
            ):
                allowed.append(
                    f"{model.__name__} {path} {params} -> {response.status_code}"
                )
            elif field in detail.get("valid_fields", []):
                # The refusal never offers it back as a field to filter by.
                allowed.append(f"{model.__name__} {path} {params} lists it as valid")
        # A filter on a field the model lacks is refused with the fields it
        # may filter by: a write-only one is never among them.
        response = wide.get(url, params={"no_such_field__eq": "a"}, headers=headers)
        detail = response.json().get("detail") if response.content else None
        offered = detail.get("valid_fields", []) if isinstance(detail, dict) else []
        if response.status_code != 422 or field in offered:
            allowed.append(
                f"{model.__name__} {path} unknown filter -> "
                f"{response.status_code}, offers {field}: {field in offered}"
            )
    assert allowed == []


def _manager(wide: Any, module: str, name: str) -> Any:
    model = _model(module, name)
    manager_class = model.Manager
    return manager_class(requester_id=env("ROOT_ID"), model_registry=_registry(wide))


@pytest.mark.security
@pytest.mark.parametrize("module,name", WRITE_ONLY_MODELS, ids=_ids())
def test_the_manager_refuses_a_criterion_or_sort_on_a_write_only_field(
    wide, module: str, name: str
) -> None:
    """Every path through the manager: a LIST's filters, a POST /search
    body's criteria (``search``), a page total (``count``), and a sort."""
    if getattr(_model(module, name), "Manager", None) is None:
        pytest.skip(f"{name} has no manager")
    manager = _manager(wide, module, name)
    for field in sorted(write_only_fields(_model(module, name))):
        for call in (
            lambda: manager.list(**{field: {"sw": "a"}}),
            lambda: manager.search(**{field: {"eq": "a"}}),
            lambda: manager.count(**{field: {"inc": "a"}}),
            lambda: manager.list(sort_by=field),
        ):
            with pytest.raises(HTTPException) as refused:
                call()
            assert refused.value.status_code == 422, (name, field)
            assert field in _invalid_fields(refused.value)


@pytest.mark.security
def test_the_server_s_own_equality_lookup_still_works(wide) -> None:
    """Plain equality, as the server looks a key up by its hash."""
    manager = _manager(
        wide, "zephyrex.extensions.auth_api_keys.BLL_Auth_APIKeys", "APIKeyModel"
    )
    assert manager.list(key_hash="no-such-hash") == []


def _search_body_key(route: APIRoute) -> Optional[str]:
    """The key a POST /search body's criteria go under (``{"api_key": {...}}``)."""
    for param in route.dependant.body_params:
        annotation = getattr(getattr(param, "field_info", None), "annotation", None)
        # The envelope's one entity key; include/fields come from the base.
        fields: List[str] = [
            name
            for name, info in (getattr(annotation, "model_fields", {}) or {}).items()
            if getattr(info.annotation, "model_fields", None)
        ]
        if len(fields) == 1:
            return fields[0]
    return None


@pytest.mark.security
def test_a_search_body_naming_a_write_only_field_is_refused(wide) -> None:
    """POST /search: a body criterion on a write-only field, as an operator
    or as a bare value (which the Search model would have dropped), is a
    422 naming it."""
    reached: Set[str] = set()
    allowed: List[str] = []
    for path, route in _generic_routes(wide, "POST", "search_resources"):
        model = _listed_model(route)
        key = _search_body_key(route)
        if model is None or key is None:
            continue
        for field in sorted(write_only_fields(model)):
            reached.add(model.__name__)
            for criterion in ({"sw": "a"}, {"eq": "a"}, "a"):
                response = wide.post(
                    _concrete(path),
                    json={key: {field: criterion}},
                    headers=_root_for(wide, model),
                )
                detail = response.json().get("detail") if response.content else None
                if response.status_code != 422 or not (
                    isinstance(detail, dict)
                    and field in detail.get("invalid_fields", [])
                ):
                    allowed.append(
                        f"{model.__name__} {path} {field}={criterion!r} "
                        f"-> {response.status_code}"
                    )
    assert "APIKeyModel" in reached, sorted(reached)
    assert allowed == []


@pytest.mark.parametrize("module,name", WRITE_ONLY_MODELS, ids=_ids())
def test_no_network_search_model_declares_a_write_only_field(
    wide, module: str, name: str
) -> None:
    """The body model POST /search parses, the model's own ``Search`` or
    the one generated for a model without one (built with the app)."""
    model = _model(module, name)
    network = getattr(model, "Network", None)
    search = getattr(network, "SEARCH", None)
    if search is None:
        pytest.skip(f"{name} has no network SEARCH model")
    for info in search.model_fields.values():
        for candidate in (info.annotation, *get_args(info.annotation)):
            declared = set(getattr(candidate, "model_fields", {}) or {})
            assert not declared & write_only_fields(model), candidate
