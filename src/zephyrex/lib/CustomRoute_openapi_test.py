# SPDX-License-Identifier: AGPL-3.0-or-later
"""A custom route's OpenAPI operation says what the route takes and how it
refuses, as the generated CRUD routes' operations do.

``register_custom_routes`` mounts each ``@custom_route`` method behind a
handler that reads its own path, query and body (``_RouteBinding``), so
FastAPI sees none of them; a client generated from the document then has no
request body, no parameters and no credentials for any custom route. These
tests walk every custom route of an app with every in-framework extension
and hold its operation to the route's own binding and spec:

- a body route documents its ``input_model`` as the JSON request body;
- every path placeholder and query parameter is a documented parameter,
  required exactly when the method's parameter has no default;
- an authenticated route takes ``authorization`` and ``X-API-Key`` and
  documents 401;
- a write takes ``If-Match`` and documents 412, and a save (PUT, PATCH,
  DELETE) 428, as does every operation anywhere that takes ``If-Match``;
- a route whose method reaches the step-up check
  (``require_recent_authentication``, or ``step_up_refusal`` raised) documents
  the 401 ``step_up_required`` refusal and its ``WWW-Authenticate`` header.
  Which routes those are is read from the code (the calls the route's method
  makes, followed through its own module and the zephyrex modules that module
  imports), never from a list.

Every walk asserts it reached named routes.
"""

from __future__ import annotations

import ast
import importlib
import inspect
import os
import textwrap
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from types import ModuleType
from typing import Any, Dict, FrozenSet, Iterable, List, Set

import pytest
from fastapi.routing import iter_route_contexts

from zephyrex.cli.OpenAPI import every_extension
from zephyrex.lib.CustomRoute import CustomRouteSpec
from zephyrex.pydantic2.fastapi.types import AuthType

_WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_SAVE_METHODS = frozenset({"PUT", "PATCH", "DELETE"})
_STEP_UP_CALLS = frozenset({"require_recent_authentication", "step_up_refusal"})
_ENDPOINT_QUALNAME = "_make_rest_endpoint.<locals>.endpoint"


@dataclass(frozen=True)
class _Route:
    path: str
    method: str
    manager: type
    method_name: str
    spec: CustomRouteSpec
    binding: Any

    @property
    def name(self) -> str:
        return f"{self.method} {self.path} ({self.manager.__name__}.{self.method_name})"


@pytest.fixture(scope="module")
def app(request, tmp_path_factory):
    """An app with every in-framework extension, as ``zephyrex openapi``
    builds it, its environment kept for the module."""
    from zephyrex.lib.Environment import refresh_settings
    from zephyrex.pydantic2.sqlalchemy import prepare_test_registry
    from zephyrex.testing.apps import build_for

    worker = os.environ.get("PYTEST_XDIST_WORKER", "main")
    patch = pytest.MonkeyPatch()
    # Last in, first out: the environment is restored, then the settings
    # read again from it, so no later module sees this one's.
    request.addfinalizer(refresh_settings)
    request.addfinalizer(patch.undo)
    patch.setenv("DATABASE_TYPE", "sqlite")
    patch.setenv("SEED_DATA", "false")
    patch.setenv("VALKEY_URI", "")
    patch.setenv("DATABASE_NAME", f"openapi_custom_{worker}_{os.getpid()}")
    patch.setenv("DATABASE_PATH", str(tmp_path_factory.mktemp("openapi_custom")))
    refresh_settings()
    prepare_test_registry()
    return build_for(
        request,
        extensions=",".join(every_extension()),
        db_prefix=f"openapi_custom.{worker}.{os.getpid()}",
    )


@pytest.fixture(scope="module")
def document(app) -> Dict[str, Any]:
    built: Dict[str, Any] = app.openapi()
    return built


@pytest.fixture(scope="module")
def custom_routes(app) -> List[_Route]:
    """Every custom route the app mounts in its schema, read from the
    handler ``register_custom_routes`` built for it."""
    found: List[_Route] = []
    for context in iter_route_contexts(app.routes):
        route = context.original_route
        endpoint = getattr(route, "endpoint", None)
        if endpoint is None or getattr(endpoint, "__qualname__", "") != (
            _ENDPOINT_QUALNAME
        ):
            continue
        if not getattr(route, "include_in_schema", True):
            continue
        captured = inspect.getclosurevars(endpoint).nonlocals
        for method in sorted(getattr(route, "methods", None) or ()):
            found.append(
                _Route(
                    path=str(context.path_format),
                    method=method,
                    manager=captured["manager_cls"],
                    method_name=captured["method_name"],
                    spec=captured["spec"],
                    binding=captured["binding"],
                )
            )
    return found


def _operation(document: Dict[str, Any], route: _Route) -> Dict[str, Any]:
    operation: Dict[str, Any] = document["paths"][route.path][route.method.lower()]
    return operation


def _parameters(operation: Dict[str, Any]) -> Dict[tuple, Dict[str, Any]]:
    return {
        (parameter["in"], parameter["name"]): parameter
        for parameter in operation.get("parameters", [])
    }


def _resolved(document: Dict[str, Any], schema: Dict[str, Any]) -> Dict[str, Any]:
    seen = 0
    while "$ref" in schema:
        seen += 1
        assert seen < 20, schema
        schema = document["components"]["schemas"][schema["$ref"].rsplit("/", 1)[-1]]
    return schema


def _reached(routes: Iterable[_Route], named: Set[str]) -> None:
    """The walk reached every named ``Manager.method``."""
    seen = {f"{r.manager.__name__}.{r.method_name}" for r in routes}
    assert named <= seen, sorted(named - seen)


def test_the_walk_reaches_named_custom_routes(custom_routes) -> None:
    _reached(
        custom_routes,
        {
            "LiveSyncManager.post_route",
            "TuningJobManager.events_route",
            "APIKeyManager.issue_route",
            "OauthClientManager.register_route",
        },
    )
    assert len(custom_routes) > 100


def test_a_body_route_documents_its_input_model(document, custom_routes) -> None:
    bodies = [r for r in custom_routes if r.binding.input_model is not None]
    _reached(bodies, {"LiveSyncManager.post_route", "TuningJobManager.submit_route"})
    missing: List[str] = []
    for route in bodies:
        content = _operation(document, route).get("requestBody", {}).get("content", {})
        schema = content.get("application/json", {}).get("schema")
        if schema is None:
            missing.append(f"{route.name}: no JSON request body")
            continue
        declared = set(
            route.binding.input_model.model_json_schema(mode="validation").get(
                "properties", {}
            )
        )
        documented = set(_resolved(document, schema).get("properties", {}))
        if documented != declared:
            missing.append(f"{route.name}: {sorted(documented)} != {sorted(declared)}")
    assert missing == []


def test_every_path_and_query_parameter_is_documented(document, custom_routes) -> None:
    with_parameters = [
        r for r in custom_routes if r.binding.path_params or r.binding.query_params
    ]
    _reached(
        with_parameters,
        {"TuningJobManager.events_route", "LiveSyncManager.events_route"},
    )
    missing: List[str] = []
    for route in with_parameters:
        documented = _parameters(_operation(document, route))
        for name in route.binding.path_params:
            parameter = documented.get(("path", name))
            if parameter is None or parameter.get("required") is not True:
                missing.append(f"{route.name}: path {name}")
        for name, (_, required) in route.binding.query_params.items():
            parameter = documented.get(("query", name))
            if parameter is None:
                missing.append(f"{route.name}: query {name}")
            elif bool(parameter.get("required", False)) != required:
                missing.append(f"{route.name}: query {name} required={required}")
    assert missing == []


def test_an_authenticated_route_documents_its_credentials(
    document, custom_routes
) -> None:
    authenticated = [
        r for r in custom_routes if r.spec.auth_type in (AuthType.JWT, AuthType.API_KEY)
    ]
    _reached(authenticated, {"APIKeyManager.issue_route", "CloudManager.files_route"})
    missing: List[str] = []
    for route in authenticated:
        operation = _operation(document, route)
        documented = _parameters(operation)
        for name in ("authorization", "X-API-Key"):
            if ("header", name) not in documented:
                missing.append(f"{route.name}: header {name}")
        if "401" not in operation.get("responses", {}):
            missing.append(f"{route.name}: 401")
    assert missing == []


def test_a_write_route_takes_if_match_and_documents_its_refusals(
    document, custom_routes
) -> None:
    writes = [r for r in custom_routes if r.method in _WRITE_METHODS]
    _reached(
        writes, {"LiveSyncManager.post_route", "MultifactorMethodManager.delete_route"}
    )
    missing: List[str] = []
    for route in writes:
        operation = _operation(document, route)
        if ("header", "If-Match") not in _parameters(operation):
            missing.append(f"{route.name}: If-Match")
        responses = operation.get("responses", {})
        if "412" not in responses:
            missing.append(f"{route.name}: 412")
        if route.method in _SAVE_METHODS and "428" not in responses:
            missing.append(f"{route.name}: 428")
    assert missing == []


def test_every_operation_taking_if_match_documents_412_and_428(document) -> None:
    taking: List[str] = []
    missing: List[str] = []
    for path, operations in document["paths"].items():
        for verb, operation in operations.items():
            if not isinstance(operation, dict):
                continue
            if ("header", "If-Match") not in _parameters(operation):
                continue
            name = f"{verb.upper()} {path}"
            taking.append(name)
            responses = operation.get("responses", {})
            if "412" not in responses:
                missing.append(f"{name}: 412")
            if verb.upper() in _SAVE_METHODS and "428" not in responses:
                missing.append(f"{name}: 428")
    assert {"DELETE /v1/oauth2/clients/{id}", "PUT /v1/oauth2/clients/{id}"} <= set(
        taking
    )
    assert missing == []


# --- step-up, read from the code ---------------------------------------------


def _module_tree(module: ModuleType) -> ast.Module:
    return ast.parse(Path(inspect.getfile(module)).read_text())


@lru_cache(maxsize=None)
def _functions_near(module_name: str) -> Dict[str, List[ast.AST]]:
    """Every function defined in ``module_name`` and in the zephyrex modules
    it imports, by name."""
    module = importlib.import_module(module_name)
    tree = _module_tree(module)
    modules = {module_name}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            if node.module.startswith("zephyrex."):
                modules.add(node.module)
        elif isinstance(node, ast.Import):
            modules.update(a.name for a in node.names if a.name.startswith("zephyrex."))
    by_name: Dict[str, List[ast.AST]] = {}
    for name in sorted(modules):
        try:
            source = importlib.import_module(name)
            body = _module_tree(source)
        except (ImportError, OSError, TypeError):
            continue
        for node in ast.walk(body):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                by_name.setdefault(node.name, []).append(node)
    return by_name


@lru_cache(maxsize=None)
def _shared_names() -> FrozenSet[str]:
    """Names every manager has (get, list, create, ...): a call to one says
    nothing about which function it reaches."""
    from zephyrex.logic.AbstractLogicManager import AbstractBLLManager

    return frozenset(dir(AbstractBLLManager))


def _called(node: ast.AST) -> Set[str]:
    names: Set[str] = set()
    for call in ast.walk(node):
        if isinstance(call, ast.Call):
            if isinstance(call.func, ast.Name):
                names.add(call.func.id)
            elif isinstance(call.func, ast.Attribute):
                names.add(call.func.attr)
    return names


def _reaches_step_up(route: _Route) -> bool:
    from zephyrex.lib.CustomRoute import _authored_method

    method = _authored_method(getattr(route.manager, route.method_name))
    start = ast.parse(textwrap.dedent(inspect.getsource(method)))
    functions = _functions_near(route.manager.__module__)
    shared = _shared_names()
    pending: List[ast.AST] = [start]
    visited: Set[int] = set()
    while pending:
        node = pending.pop()
        if id(node) in visited:
            continue
        visited.add(id(node))
        called = _called(node)
        if called & _STEP_UP_CALLS:
            return True
        for name in called - shared:
            pending.extend(functions.get(name, []))
    return False


def test_a_step_up_route_documents_the_refusal(document, custom_routes) -> None:
    stepping = [r for r in custom_routes if _reaches_step_up(r)]
    _reached(
        stepping,
        {
            "APIKeyManager.issue_route",
            "UserMergeManager.consent_route",
            "MultifactorMethodManager.disable_route",
            "MultifactorMethodManager.delete_route",
            "OauthProtocolManager.decision_route",
        },
    )
    missing: List[str] = []
    for route in stepping:
        refusal = _operation(document, route).get("responses", {}).get("401", {})
        text = repr(refusal)
        if "step_up_required" not in text:
            missing.append(f"{route.name}: 401 step_up_required")
        if "WWW-Authenticate" not in refusal.get("headers", {}):
            missing.append(f"{route.name}: WWW-Authenticate")
        if not getattr(route.spec, "step_up", False):
            missing.append(f"{route.name}: @custom_route(step_up=True)")
    assert missing == []


def test_only_step_up_routes_are_marked(custom_routes) -> None:
    marked = [r for r in custom_routes if getattr(r.spec, "step_up", False)]
    _reached(marked, {"APIKeyManager.issue_route"})
    assert [r.name for r in marked if not _reaches_step_up(r)] == []
