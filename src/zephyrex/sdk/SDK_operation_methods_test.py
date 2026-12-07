# SPDX-License-Identifier: AGPL-3.0-or-later
"""Every SDK calls each standard operation with the method and path the
server registers for it (2026-12-07).

The server serves search as ``POST <resource>/search`` with the criteria in
the body under the resource's name; the SDK contract (``SDKModel``), the
Python runtime (``ResourceManager.search``) and so every generated SDK
(Python, TypeScript, Rust) sent ``GET`` with the criteria in the query
string, which the server answers 405. These tests take the methods from the
routes ``create_router_from_manager`` registers, never from a list of their
own, so the SDKs cannot drift from the server again."""

from __future__ import annotations

import inspect
import re
from typing import Any, Dict, Iterator, Set, Tuple

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from zephyrex.extensions.meta_sdk_rs import RustSDKEmitter
from zephyrex.extensions.meta_sdk_ts import TypeScriptSDKEmitter
from zephyrex.pydantic2.fastapi import create_router_from_manager
from zephyrex.pydantic2.fastapi import routes_test as served_resource
from zephyrex.sdk.AbstractSDKHandler import AbstractSDKHandler, ResourceManager
from zephyrex.sdk.SDKGenerator import generate_sdk_handler_for
from zephyrex.sdk.SDKModel import STANDARD_OPERATIONS, describe_manager

# An in-memory resource with every standard route, served by the real route
# registration (``pydantic2/fastapi/routes_test.py`` builds it).
WidgetManager = served_resource.WidgetManager
WidgetModel = served_resource.WidgetModel
RESOURCE = describe_manager(WidgetManager)
OPERATIONS = {operation.name: operation for operation in STANDARD_OPERATIONS}


def _router() -> APIRouter:
    registry = served_resource._Registry(WidgetModel, served_resource.OwnerModel)
    return create_router_from_manager(WidgetManager, registry)


def _app() -> FastAPI:
    app = FastAPI()
    app.state.model_registry = served_resource._Registry(
        WidgetModel, served_resource.OwnerModel
    )
    app.include_router(_router())
    return app


def _routes(routes: Any) -> Iterator[Any]:
    """Every endpoint route (a path and its methods), also inside routers
    kept nested."""
    for route in routes:
        if isinstance(route, APIRoute) or getattr(route, "methods", None):
            yield route
        else:
            yield from _routes(getattr(route, "routes", None) or ())


def _served_path(path: str, prefix: str) -> str:
    """The path a route answers at: the router keeps a collection route
    (``""``) unprefixed until it is included under its prefix."""
    return path if path.startswith(prefix) else prefix + path


@pytest.fixture(scope="module")
def served() -> Set[Tuple[str, str]]:
    """(METHOD, path) for every route the server registers for the resource."""
    router = _router()
    return {
        (method, _served_path(route.path, router.prefix))
        for route in _routes(router.routes)
        for method in route.methods
    }


@pytest.fixture
def rows():
    WidgetManager.rows.clear()
    for name in ("a", "b"):
        row = WidgetModel(id=f"w-{name}", name=name)
        WidgetManager.rows[row.id] = row
    yield WidgetManager.rows
    WidgetManager.rows.clear()


def test_the_resource_is_the_routed_one(served):
    assert RESOURCE.endpoint == "/v1/widget"
    assert served, "the server's routes were found"
    assert ("POST", "/v1/widget/search") in served
    assert ("GET", "/v1/widget") in served
    # Negative control: the derived set is the server's, not "anything".
    assert ("GET", "/v1/widget/search") not in served


@pytest.mark.parametrize("name", sorted(OPERATIONS))
def test_the_contract_uses_the_registered_method(served, name):
    operation = OPERATIONS[name]
    path = RESOURCE.endpoint + operation.path_suffix
    assert (
        operation.http_method,
        path,
    ) in served, f"SDK {name}: {operation.http_method} {path} is not a registered route"


# ``http.request("VERB", `path``` (TypeScript) and ``http.request("VERB",
# "path"`` or ``&format!("path", id)`` (Rust).
_EMITTED_CALL = re.compile(
    r'http\.request\("(\w+)",\s*(?:`([^`]+)`|"([^"]+)"|&format!\("([^"]+)", id\))'
)


def _emitted_call(text: str) -> Tuple[str, str]:
    """(VERB, path with ``{id}``) of the one request a rendered method makes."""
    (match,) = _EMITTED_CALL.finditer(text)
    verb, ts_path, plain, formatted = match.groups()
    path = ts_path or plain or formatted
    return verb, path.replace("${id}", "{id}").replace("{}", "{id}")


@pytest.mark.parametrize(
    "emitter", [TypeScriptSDKEmitter, RustSDKEmitter], ids=["typescript", "rust"]
)
@pytest.mark.parametrize("name", sorted(OPERATIONS))
def test_each_emitted_sdk_uses_the_registered_method(served, emitter, name):
    rendered = emitter._render_method(RESOURCE, OPERATIONS[name])
    verb, path = _emitted_call(rendered)
    assert (verb, path) in served, f"{emitter.__name__} {name}: {verb} {path}"


def test_the_python_runtime_uses_the_registered_method(served):
    """``ResourceManager`` is what the generated Python SDK calls."""
    for name, operation in OPERATIONS.items():
        source = inspect.getsource(getattr(ResourceManager, name))
        verbs = re.findall(r'_request\(\s*"(\w+)"', source)
        assert verbs, name
        path = RESOURCE.endpoint + operation.path_suffix
        for verb in verbs:
            assert (verb, path) in served, f"ResourceManager.{name}: {verb} {path}"


def _generated_sdk(client: TestClient) -> Any:
    namespace: Dict[str, Any] = {}
    exec(compile(generate_sdk_handler_for(WidgetManager), "<sdk>", "exec"), namespace)
    (cls,) = [
        value
        for value in namespace.values()
        if isinstance(value, type)
        and issubclass(value, AbstractSDKHandler)
        and value is not AbstractSDKHandler
    ]
    return cls(base_url="http://testserver", http_client=client)


def test_a_generated_sdk_searches_the_server(rows):
    with TestClient(_app()) as client:
        sdk = _generated_sdk(client)
        found = sdk.search({"name": "b"})
        assert [row["name"] for row in found["widgets"]] == ["b"]
        everything = sdk.search({}, limit=1)
        assert len(everything["widgets"]) == 1, "paging travels in the query"


def test_the_search_body_is_wrapped_in_the_resource_name(rows):
    """The server reads search criteria from ``{<resource>: {...}}``; a bare
    body is not a filter."""
    with TestClient(_app()) as client:
        wrapped = client.post("/v1/widget/search", json={"widget": {"name": "a"}})
        assert [row["name"] for row in wrapped.json()["widgets"]] == ["a"]
        # Not served: 405, or 404 where FastAPI matches the method with the path.
        assert client.get("/v1/widget/search", params={"name": "a"}).status_code in (
            404,
            405,
        )
