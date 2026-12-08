# SPDX-License-Identifier: AGPL-3.0-or-later
"""Tests for the @custom_route contract (Item 40)."""

from __future__ import annotations

import asyncio
import dataclasses
from types import SimpleNamespace

import pytest
from pydantic import BaseModel

from zephyrex.lib.CustomRoute import (
    AbstractActionEndpoint,
    CustomRouteSpec,
    ExposeIn,
    _infer_graphql_kind,
    custom_route,
    generate_test_scaffold,
    get_custom_route_spec,
    has_existing_scaffold,
    iter_custom_routes,
    register_custom_routes,
    register_custom_routes_to_graphql,
    reset_graphql_registrations,
    resolve_auth_type,
    write_test_scaffold,
)
from zephyrex.pydantic2.fastapi.types import AuthType
from zephyrex.pydantic2.strawberry import (
    FieldKind,
    GraphQLContributionRegistry,
)


class PromoteIn(BaseModel):
    target_id: str
    role: str


class PromoteOut(BaseModel):
    ok: bool
    new_role: str


class DemoteIn(BaseModel):
    target_id: str


class DemoteOut(BaseModel):
    ok: bool


class FetchOut(BaseModel):
    items: list[str]


def test_custom_route_attaches_spec():
    @custom_route(
        method="POST",
        path="/promote",
        input_model=PromoteIn,
        output_model=PromoteOut,
    )
    def promote(self, body: PromoteIn) -> PromoteOut:
        return PromoteOut(ok=True, new_role=body.role)

    spec = get_custom_route_spec(promote)
    assert spec is not None
    assert spec.method == "POST"
    assert spec.path == "/promote"
    assert spec.input_model is PromoteIn
    assert spec.output_model is PromoteOut
    assert spec.authentication_type == "session"
    assert spec.expose_in == frozenset({ExposeIn.ALL})


def test_missing_output_model_raises():
    with pytest.raises(ValueError, match="output_model is required"):

        @custom_route(method="POST", path="/x", input_model=PromoteIn)
        def bad(self, body):
            return None


@pytest.mark.parametrize(
    "options",
    [
        {"output_model": PromoteOut, "expose_in": (ExposeIn.REST,)},
        {},
        {"expose_in": (ExposeIn.REST, ExposeIn.GRAPHQL)},
    ],
    ids=["with-output-model", "default-exposure", "also-graphql"],
)
def test_a_response_class_route_is_rest_only_without_output_model(options):
    from fastapi.responses import PlainTextResponse

    with pytest.raises(ValueError, match="exposed on REST only"):

        @custom_route(
            method="GET", path="/x", response_class=PlainTextResponse, **options
        )
        def bad(self):
            return None


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH"])
def test_non_get_missing_input_model_raises(method):
    with pytest.raises(ValueError, match="requires an input_model"):

        @custom_route(method=method, path="/x", output_model=PromoteOut)
        def bad(self):
            return None


def test_get_without_input_model_is_ok():
    @custom_route(method="GET", path="/things", output_model=FetchOut)
    def fetch(self):
        return FetchOut(items=[])

    spec = get_custom_route_spec(fetch)
    assert spec is not None
    assert spec.method == "GET"
    assert spec.input_model is None


def test_delete_without_input_model_is_ok():
    @custom_route(method="DELETE", path="/things/{id}", output_model=FetchOut)
    def remove(self, id: str):
        return FetchOut(items=[])

    spec = get_custom_route_spec(remove)
    assert spec is not None
    assert spec.method == "DELETE"
    assert spec.input_model is None


def test_method_is_uppercased():
    @custom_route(
        method="post", path="/x", input_model=PromoteIn, output_model=PromoteOut
    )
    def lower(self, body):
        return None

    assert get_custom_route_spec(lower).method == "POST"


def test_iter_custom_routes_walks_class_sorted():
    class FakeManager:
        @custom_route(
            method="POST",
            path="/promote",
            input_model=PromoteIn,
            output_model=PromoteOut,
        )
        def promote(self, body):
            return None

        @custom_route(
            method="POST",
            path="/demote",
            input_model=DemoteIn,
            output_model=DemoteOut,
        )
        def demote(self, body):
            return None

        @custom_route(method="GET", path="/fetch", output_model=FetchOut)
        def fetch(self):
            return None

        def untagged(self):
            return None

    pairs = iter_custom_routes(FakeManager)
    names = [name for name, _ in pairs]
    assert names == ["demote", "fetch", "promote"]
    assert all(isinstance(spec, CustomRouteSpec) for _, spec in pairs)


def test_iter_custom_routes_empty_class():
    class Empty:
        pass

    assert iter_custom_routes(Empty) == []


def test_expose_in_str_enum_round_trip():
    assert ExposeIn.REST == "rest"
    assert ExposeIn.SDK == "sdk"
    assert ExposeIn.GRAPHQL == "graphql"
    assert ExposeIn.ALL == "all"
    assert ExposeIn("rest") is ExposeIn.REST
    assert ExposeIn("all") is ExposeIn.ALL
    assert str(ExposeIn.REST.value) == "rest"


def test_custom_route_spec_is_frozen():
    spec = CustomRouteSpec(
        method="GET",
        path="/x",
        input_model=None,
        output_model=FetchOut,
    )
    assert dataclasses.is_dataclass(spec)
    with pytest.raises(dataclasses.FrozenInstanceError):
        spec.method = "POST"


def test_custom_route_full_options():
    @custom_route(
        method="POST",
        path="/promote",
        input_model=PromoteIn,
        output_model=PromoteOut,
        authentication_type="api_key",
        openapi_tags=["admin", "users"],
        expose_in=[ExposeIn.REST, ExposeIn.SDK],
        graphql_kind="mutation",
        summary="Promote a user",
        description="Promotes a user to a higher role.",
    )
    def promote(self, body):
        return None

    spec = get_custom_route_spec(promote)
    assert spec.authentication_type == "api_key"
    assert spec.openapi_tags == ("admin", "users")
    assert spec.expose_in == frozenset({ExposeIn.REST, ExposeIn.SDK})
    assert spec.graphql_kind == "mutation"
    assert spec.summary == "Promote a user"
    assert spec.description == "Promotes a user to a higher role."
    assert spec.auth_type is AuthType.API_KEY


@pytest.mark.parametrize(
    ("authentication_type", "expected"),
    [
        ("session", AuthType.JWT),
        ("jwt", AuthType.JWT),
        ("none", AuthType.NONE),
        ("api_key", AuthType.API_KEY),
        ("basic", AuthType.BASIC),
    ],
)
def test_resolve_auth_type(authentication_type, expected):
    assert resolve_auth_type(authentication_type) is expected


def test_default_authentication_requires_a_signed_in_requester():
    @custom_route(method="GET", path="/me", output_model=FetchOut)
    def me(self):
        return None

    assert get_custom_route_spec(me).auth_type is AuthType.JWT


def test_unknown_authentication_type_raises():
    with pytest.raises(ValueError, match="unknown authentication_type 'cookie'"):

        @custom_route(
            method="GET",
            path="/x",
            output_model=FetchOut,
            authentication_type="cookie",
        )
        def fetch(self):
            return None


def test_abstract_action_endpoint_supports_decorator():
    class PromoteAction(AbstractActionEndpoint):
        prefix = "/v1/actions"

        @custom_route(
            method="POST",
            path="/promote",
            input_model=PromoteIn,
            output_model=PromoteOut,
        )
        def run(self, body):
            return PromoteOut(ok=True, new_role=body.role)

    pairs = iter_custom_routes(PromoteAction)
    assert len(pairs) == 1
    assert pairs[0][0] == "run"
    assert pairs[0][1].path == "/promote"


def test_get_custom_route_spec_returns_none_for_undecorated():
    def plain():
        return None

    assert get_custom_route_spec(plain) is None


# ---------------------------------------------------------------------------
# GraphQL emission (Item 40 GraphQL half)
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _isolated_graphql_registrations():
    """Each GraphQL test gets a fresh registration cache so manager classes
    declared inside one test don't leak into another."""
    reset_graphql_registrations()
    yield
    reset_graphql_registrations()


def _run(coro):
    return asyncio.run(coro)


def test_infer_graphql_kind_get_is_query():
    spec = CustomRouteSpec(
        method="GET",
        path="/x",
        input_model=None,
        output_model=FetchOut,
    )
    assert _infer_graphql_kind(spec) == "query"


@pytest.mark.parametrize("verb", ["POST", "PUT", "PATCH", "DELETE"])
def test_infer_graphql_kind_non_get_is_mutation(verb):
    spec = CustomRouteSpec(
        method=verb,
        path="/x",
        input_model=PromoteIn if verb != "DELETE" else None,
        output_model=PromoteOut,
    )
    assert _infer_graphql_kind(spec) == "mutation"


def test_infer_graphql_kind_explicit_override_wins():
    spec = CustomRouteSpec(
        method="POST",
        path="/x",
        input_model=PromoteIn,
        output_model=PromoteOut,
        graphql_kind="query",
    )
    assert _infer_graphql_kind(spec) == "query"


def test_infer_graphql_kind_invalid_override_raises():
    spec = CustomRouteSpec(
        method="POST",
        path="/x",
        input_model=PromoteIn,
        output_model=PromoteOut,
        graphql_kind="subscription",
    )
    with pytest.raises(ValueError, match="Invalid graphql_kind"):
        _infer_graphql_kind(spec)


def _registration_only(**_):
    raise AssertionError("these tests do not run the resolver")


def test_register_post_emits_mutation():
    class ManagerA:
        @custom_route(
            method="POST",
            path="/promote",
            input_model=PromoteIn,
            output_model=PromoteOut,
        )
        def promote(self, body):
            return PromoteOut(ok=True, new_role=body.role)

    reg = GraphQLContributionRegistry()
    n = register_custom_routes_to_graphql(
        ManagerA, _registration_only, contribution_registry=reg
    )
    assert n == 1

    mutations = reg.resolve_fields(FieldKind.MUTATION)
    queries = reg.resolve_fields(FieldKind.QUERY)
    assert "manager_a_promote" in mutations
    assert "manager_a_promote" not in queries
    assert mutations["manager_a_promote"].return_type is PromoteOut
    assert mutations["manager_a_promote"].args == {"input": PromoteIn}


def test_register_get_emits_query():
    class ManagerB:
        @custom_route(method="GET", path="/items", output_model=FetchOut)
        def list_items(self):
            return FetchOut(items=["a", "b"])

    reg = GraphQLContributionRegistry()
    register_custom_routes_to_graphql(
        ManagerB, _registration_only, contribution_registry=reg
    )
    queries = reg.resolve_fields(FieldKind.QUERY)
    assert "manager_b_list_items" in queries
    assert queries["manager_b_list_items"].return_type is FetchOut
    assert queries["manager_b_list_items"].args == {}


def test_explicit_graphql_kind_query_for_post():
    class ManagerC:
        @custom_route(
            method="POST",
            path="/search",
            input_model=PromoteIn,
            output_model=FetchOut,
            graphql_kind="query",
        )
        def search(self, body):
            return FetchOut(items=[body.role])

    reg = GraphQLContributionRegistry()
    register_custom_routes_to_graphql(
        ManagerC, _registration_only, contribution_registry=reg
    )
    assert "manager_c_search" in reg.resolve_fields(FieldKind.QUERY)
    assert "manager_c_search" not in reg.resolve_fields(FieldKind.MUTATION)


def test_expose_in_excluding_graphql_skips_registration():
    class ManagerD:
        @custom_route(
            method="POST",
            path="/promote",
            input_model=PromoteIn,
            output_model=PromoteOut,
            expose_in=[ExposeIn.REST, ExposeIn.SDK],
        )
        def promote(self, body):
            return None

    reg = GraphQLContributionRegistry()
    n = register_custom_routes_to_graphql(
        ManagerD, _registration_only, contribution_registry=reg
    )
    assert n == 0
    assert reg.resolve_fields(FieldKind.MUTATION) == {}


def test_expose_in_graphql_explicit_registers():
    class ManagerE:
        @custom_route(
            method="POST",
            path="/run",
            input_model=PromoteIn,
            output_model=PromoteOut,
            expose_in=[ExposeIn.GRAPHQL],
        )
        def run(self, body):
            return PromoteOut(ok=True, new_role=body.role)

    reg = GraphQLContributionRegistry()
    register_custom_routes_to_graphql(
        ManagerE, _registration_only, contribution_registry=reg
    )
    assert "manager_e_run" in reg.resolve_fields(FieldKind.MUTATION)


def test_resolver_invokes_method_and_coerces_dict_to_output_model():
    class ManagerF:
        @custom_route(
            method="POST",
            path="/promote",
            input_model=PromoteIn,
            output_model=PromoteOut,
        )
        def promote(self, body):
            return {"ok": True, "new_role": body.role}

    reg = GraphQLContributionRegistry()
    register_custom_routes_to_graphql(
        ManagerF,
        manager_factory=lambda **_: ManagerF(),
        contribution_registry=reg,
    )
    contribution = reg.resolve_fields(FieldKind.MUTATION)["manager_f_promote"]
    payload = PromoteIn(target_id="u1", role="admin")
    result = _run(contribution.resolver(info=None, input=payload))
    assert isinstance(result, PromoteOut)
    assert result.ok is True
    assert result.new_role == "admin"


def test_resolver_passes_through_model_instance():
    class ManagerG:
        @custom_route(
            method="POST",
            path="/demote",
            input_model=DemoteIn,
            output_model=DemoteOut,
        )
        def demote(self, body):
            return DemoteOut(ok=True)

    reg = GraphQLContributionRegistry()
    register_custom_routes_to_graphql(
        ManagerG,
        manager_factory=lambda **_: ManagerG(),
        contribution_registry=reg,
    )
    contribution = reg.resolve_fields(FieldKind.MUTATION)["manager_g_demote"]
    result = _run(contribution.resolver(info=None, input=DemoteIn(target_id="u1")))
    assert isinstance(result, DemoteOut)
    assert result.ok is True


def test_register_is_idempotent_for_repeated_calls():
    class ManagerH:
        @custom_route(
            method="POST",
            path="/promote",
            input_model=PromoteIn,
            output_model=PromoteOut,
        )
        def promote(self, body):
            return PromoteOut(ok=True, new_role=body.role)

    reg = GraphQLContributionRegistry()
    n1 = register_custom_routes_to_graphql(
        ManagerH, _registration_only, contribution_registry=reg
    )
    n2 = register_custom_routes_to_graphql(
        ManagerH, _registration_only, contribution_registry=reg
    )
    assert n1 == 1
    assert n2 == 0
    mutations = reg.resolve_fields(FieldKind.MUTATION)
    assert len(mutations) == 1


def test_reset_registry_receives_the_routes_again():
    """The process-wide registry is reset between apps by clearing its
    contents; the next app's schema must still get every route."""

    class ManagerR:
        @custom_route(
            method="POST",
            path="/promote",
            input_model=PromoteIn,
            output_model=PromoteOut,
        )
        def promote(self, body):
            return None

    reg = GraphQLContributionRegistry()
    assert (
        register_custom_routes_to_graphql(
            ManagerR, _registration_only, contribution_registry=reg
        )
        == 1
    )
    reg.reset()
    assert (
        register_custom_routes_to_graphql(
            ManagerR, _registration_only, contribution_registry=reg
        )
        == 1
    )
    assert "manager_r_promote" in reg.resolve_fields(FieldKind.MUTATION)


def test_get_resolver_with_no_input_model():
    class ManagerI:
        @custom_route(method="GET", path="/things", output_model=FetchOut)
        def list_things(self):
            return FetchOut(items=["x"])

    reg = GraphQLContributionRegistry()
    register_custom_routes_to_graphql(
        ManagerI,
        manager_factory=lambda **_: ManagerI(),
        contribution_registry=reg,
    )
    contribution = reg.resolve_fields(FieldKind.QUERY)["manager_i_list_things"]
    result = _run(contribution.resolver(info=None))
    assert isinstance(result, FetchOut)
    assert result.items == ["x"]


def test_resolver_hands_the_method_the_context_request_and_response():
    class ManagerR:
        @custom_route(method="GET", path="/context", output_model=FetchOut)
        def context(self, request, response):
            return FetchOut(items=[request, response])

    reg = GraphQLContributionRegistry()
    register_custom_routes_to_graphql(
        ManagerR,
        manager_factory=lambda **_: ManagerR(),
        contribution_registry=reg,
    )
    contribution = reg.resolve_fields(FieldKind.QUERY)["manager_r_context"]
    info = SimpleNamespace(
        context={"request": "the-request", "response": "the-response"}
    )
    result = _run(contribution.resolver(info=info))
    assert result.items == ["the-request", "the-response"]


def test_register_uses_method_description_or_summary():
    class ManagerJ:
        @custom_route(
            method="POST",
            path="/promote",
            input_model=PromoteIn,
            output_model=PromoteOut,
            summary="Promote a user",
            description="Detailed description",
        )
        def promote(self, body):
            return None

    reg = GraphQLContributionRegistry()
    register_custom_routes_to_graphql(
        ManagerJ, _registration_only, contribution_registry=reg
    )
    contribution = reg.resolve_fields(FieldKind.MUTATION)["manager_j_promote"]
    assert contribution.description == "Detailed description"


def test_register_uses_summary_when_description_absent():
    class ManagerK:
        @custom_route(
            method="POST",
            path="/promote",
            input_model=PromoteIn,
            output_model=PromoteOut,
            summary="Promote a user",
        )
        def promote(self, body):
            return None

    reg = GraphQLContributionRegistry()
    register_custom_routes_to_graphql(
        ManagerK, _registration_only, contribution_registry=reg
    )
    contribution = reg.resolve_fields(FieldKind.MUTATION)["manager_k_promote"]
    assert contribution.description == "Promote a user"


def test_multiple_routes_on_one_manager_register_independently():
    class ManagerL:
        @custom_route(
            method="POST",
            path="/promote",
            input_model=PromoteIn,
            output_model=PromoteOut,
        )
        def promote(self, body):
            return None

        @custom_route(method="GET", path="/things", output_model=FetchOut)
        def list_things(self):
            return None

        @custom_route(
            method="POST",
            path="/demote",
            input_model=DemoteIn,
            output_model=DemoteOut,
        )
        def demote(self, body):
            return None

    reg = GraphQLContributionRegistry()
    n = register_custom_routes_to_graphql(
        ManagerL, _registration_only, contribution_registry=reg
    )
    assert n == 3
    mutations = reg.resolve_fields(FieldKind.MUTATION)
    queries = reg.resolve_fields(FieldKind.QUERY)
    assert {"manager_l_promote", "manager_l_demote"} == set(mutations.keys())
    assert "manager_l_list_things" in queries


# ---------------------------------------------------------------------------
# Test scaffolding generation (Item 40 — auto-emitted baseline tests)
# ---------------------------------------------------------------------------


class _ScaffoldManager:
    """Module-level so the generated scaffold has a stable import path."""

    @custom_route(
        method="POST",
        path="/promote",
        input_model=PromoteIn,
        output_model=PromoteOut,
        summary="Promote a member",
    )
    def promote(self, body: PromoteIn) -> PromoteOut:
        return PromoteOut(ok=True, new_role=body.role)

    @custom_route(
        method="GET",
        path="/items",
        output_model=FetchOut,
    )
    def list_items(self) -> FetchOut:
        return FetchOut(items=[])

    @custom_route(
        method="DELETE",
        path="/items/{item_id}",
        output_model=DemoteOut,
    )
    def delete_item(self, item_id: str) -> DemoteOut:
        return DemoteOut(ok=True)


def test_generate_test_scaffold_emits_three_tests_per_post_route():
    """A POST route with input_model produces auth + validation + happy
    path tests (3 tests total)."""

    class M:
        @custom_route(
            method="POST",
            path="/promote",
            input_model=PromoteIn,
            output_model=PromoteOut,
        )
        def promote(self, body): ...

    text = generate_test_scaffold(M)
    assert "def test_promote_unauthenticated_returns_401" in text
    assert "def test_promote_invalid_body_returns_422" in text
    assert "def test_promote_happy_path" in text


def test_generate_test_scaffold_skips_validation_for_get_routes():
    """A GET route has no body to malform, so the validation test
    is skipped — only auth and happy-path tests are emitted."""

    class M:
        @custom_route(method="GET", path="/items", output_model=FetchOut)
        def list_items(self): ...

    text = generate_test_scaffold(M)
    assert "def test_list_items_unauthenticated_returns_401" in text
    assert "def test_list_items_invalid_body_returns_422" not in text
    assert "def test_list_items_happy_path" in text


def test_generate_test_scaffold_skips_validation_for_delete_routes():
    """DELETE behaves like GET for the scaffold (no body validation)."""

    class M:
        @custom_route(method="DELETE", path="/x", output_model=DemoteOut)
        def remove(self): ...

    text = generate_test_scaffold(M)
    assert "def test_remove_invalid_body_returns_422" not in text


def test_generate_test_scaffold_substitutes_path_params():
    """``{id}`` style path params get scaffold values inlined into the
    request URL so the generated test doesn't 404."""

    class M:
        @custom_route(method="GET", path="/items/{item_id}", output_model=FetchOut)
        def get_item(self): ...

    text = generate_test_scaffold(M)
    assert "/items/scaffold-item_id" in text


def test_generate_test_scaffold_populates_required_fields():
    """Body fields with str annotations get ``scaffold-{name}`` values;
    int fields get ``1``; the generator picks deterministic defaults so
    the scaffold is byte-stable across regenerations."""

    class IntInput(BaseModel):
        amount: int
        memo: str

    class M:
        @custom_route(
            method="POST",
            path="/charge",
            input_model=IntInput,
            output_model=DemoteOut,
        )
        def charge(self, body): ...

    text = generate_test_scaffold(M)
    assert "'amount': 1" in text
    assert "'memo': 'scaffold-memo'" in text


def test_generate_test_scaffold_is_byte_stable():
    """Item 25's deterministic-regeneration contract: regenerating the
    scaffold produces the same bytes."""

    class M:
        @custom_route(
            method="POST",
            path="/promote",
            input_model=PromoteIn,
            output_model=PromoteOut,
        )
        def promote(self, body): ...

    a = generate_test_scaffold(M)
    b = generate_test_scaffold(M)
    assert a == b


def test_generate_test_scaffold_empty_for_no_routes():
    """A class with no @custom_route methods returns the empty string."""

    class M:
        def regular_method(self): ...

    assert generate_test_scaffold(M) == ""


def test_generate_test_scaffold_includes_import_for_manager():
    """The generated header imports the manager class from its real
    module path so the test client can build a router against it."""

    text = generate_test_scaffold(_ScaffoldManager)
    # Under pytest's ``--import-mode=importlib`` the same test module can
    # surface as either the dotted (``zephyrex.lib.CustomRoute_test``)
    # or the short (``CustomRoute_test``) form depending on collection
    # order across xdist workers; both target the same module file so
    # accept either as a correct ``from <module> import _ScaffoldManager``.
    expected_module = _ScaffoldManager.__module__
    assert f"from {expected_module} import _ScaffoldManager" in text


def test_generate_test_scaffold_emits_test_client_fixture():
    """The fixture builds a FastAPI app with register_custom_routes
    so generated tests share the production routing path."""

    text = generate_test_scaffold(_ScaffoldManager)
    assert "def client():" in text
    assert "register_custom_routes(app.router, _ScaffoldManager)" in text


def test_generate_test_scaffold_handles_multi_route_manager():
    """A manager with multiple routes emits all three test functions
    per POST/PUT/PATCH route, two per GET/DELETE route."""

    text = generate_test_scaffold(_ScaffoldManager)
    # promote: 3 tests (POST)
    assert "def test_promote_unauthenticated_returns_401" in text
    assert "def test_promote_invalid_body_returns_422" in text
    assert "def test_promote_happy_path" in text
    # list_items: 2 tests (GET)
    assert "def test_list_items_unauthenticated_returns_401" in text
    assert "def test_list_items_happy_path" in text
    assert "def test_list_items_invalid_body_returns_422" not in text
    # delete_item: 2 tests (DELETE) + path-param substitution
    assert "def test_delete_item_unauthenticated_returns_401" in text
    assert "def test_delete_item_happy_path" in text
    assert "def test_delete_item_invalid_body_returns_422" not in text


def test_generate_test_scaffold_output_compiles():
    """The generated source is valid Python — compile() must succeed."""

    text = generate_test_scaffold(_ScaffoldManager)
    compile(text, "<scaffold>", "exec")


def test_write_test_scaffold_creates_file(tmp_path):
    """``write_test_scaffold`` writes the scaffold under the convention
    ``{ManagerName}_custom_routes_scaffold_test.py``."""

    target = write_test_scaffold(_ScaffoldManager, str(tmp_path))
    assert target is not None
    assert target.endswith("_ScaffoldManager_custom_routes_scaffold_test.py")
    import os

    assert os.path.exists(target)


def test_write_test_scaffold_preserves_existing_by_default(tmp_path):
    """Codegen must not clobber author-edited scaffolds — the second
    call returns None and leaves the existing file untouched."""

    first = write_test_scaffold(_ScaffoldManager, str(tmp_path))
    assert first is not None
    with open(first, "r", encoding="utf-8") as fh:
        contents = fh.read()
    # Author "edits" the scaffold.
    sentinel = "# AUTHOR EDIT: do not regenerate"
    with open(first, "w", encoding="utf-8") as fh:
        fh.write(sentinel + "\n" + contents)
    second = write_test_scaffold(_ScaffoldManager, str(tmp_path))
    assert second is None
    with open(first, "r", encoding="utf-8") as fh:
        assert sentinel in fh.read()


def test_write_test_scaffold_overwrites_when_explicit(tmp_path):
    """``overwrite=True`` re-emits the scaffold even when the file
    exists — used by the ``regenerate-all`` codegen command."""

    first = write_test_scaffold(_ScaffoldManager, str(tmp_path))
    assert first is not None
    with open(first, "w", encoding="utf-8") as fh:
        fh.write("# author edit")
    second = write_test_scaffold(_ScaffoldManager, str(tmp_path), overwrite=True)
    assert second == first
    with open(first, "r", encoding="utf-8") as fh:
        assert "# author edit" not in fh.read()


def test_has_existing_scaffold(tmp_path):
    """The codegen helper that callers consult before regenerating."""

    assert not has_existing_scaffold(_ScaffoldManager, str(tmp_path))
    write_test_scaffold(_ScaffoldManager, str(tmp_path))
    assert has_existing_scaffold(_ScaffoldManager, str(tmp_path))


def test_write_test_scaffold_returns_none_for_no_routes(tmp_path):
    """A manager with no @custom_route methods does not emit a scaffold."""

    class M: ...

    assert write_test_scaffold(M, str(tmp_path)) is None


def test_generate_test_scaffold_no_header_omits_imports():
    """``include_header=False`` produces just the test functions — used
    when appending scaffolds to an existing test file."""

    text = generate_test_scaffold(_ScaffoldManager, include_header=False)
    assert "from fastapi.testclient" not in text
    assert "def test_promote_" in text


def test_a_raw_body_write_route_needs_no_input_model():
    @custom_route(
        method="POST",
        path="/raw",
        output_model=DemoteOut,
        raw_body=True,
        expose_in=(ExposeIn.REST,),
    )
    def take(self, request):
        return DemoteOut(ok=True)

    spec = get_custom_route_spec(take)
    assert spec is not None and spec.raw_body and spec.input_model is None


@pytest.mark.parametrize(
    "options",
    [
        {"method": "POST", "input_model": PromoteIn, "expose_in": (ExposeIn.REST,)},
        {"method": "GET", "expose_in": (ExposeIn.REST,)},
        {"method": "POST"},
        {"method": "POST", "expose_in": (ExposeIn.REST, ExposeIn.GRAPHQL)},
    ],
    ids=["with-input-model", "get", "default-exposure", "also-graphql"],
)
def test_a_raw_body_route_is_a_rest_write_without_input_model(options):
    with pytest.raises(ValueError, match="raw_body route"):

        @custom_route(path="/raw", output_model=DemoteOut, raw_body=True, **options)
        def bad(self, request):
            return None


class _RawBodyManager:
    """The smallest manager a REST custom route builds: no registry."""

    def __init__(self, requester_id=None, **_):
        self.requester_id = requester_id

    @custom_route(
        method="POST",
        path="/raw",
        output_model=FetchOut,
        authentication_type="none",
        raw_body=True,
        expose_in=(ExposeIn.REST,),
    )
    async def take(self, request):
        return FetchOut(items=[(await request.body()).decode()])


def test_a_raw_body_route_hands_the_method_the_body_unparsed():
    """Before raw_body, every POST custom route parsed its body as JSON, so
    a raw RFC 5322 message (or any non-JSON body) was refused with 400."""
    from fastapi import APIRouter, FastAPI
    from fastapi.testclient import TestClient

    router = APIRouter()
    assert register_custom_routes(router, _RawBodyManager) == 1
    app = FastAPI()
    app.include_router(router)
    raw = "Subject: hi\r\n\r\nnot JSON {"
    answered = TestClient(app).post(
        "/raw", content=raw, headers={"Content-Type": "message/rfc822"}
    )
    assert answered.status_code == 200, answered.text
    assert answered.json() == {"items": [raw]}


def test_a_raw_body_route_must_take_the_request():
    from fastapi import APIRouter

    class NoRequest:
        @custom_route(
            method="POST",
            path="/raw",
            output_model=FetchOut,
            raw_body=True,
            expose_in=(ExposeIn.REST,),
        )
        def take(self):
            return FetchOut(items=[])

    with pytest.raises(TypeError, match="'request' parameter"):
        register_custom_routes(APIRouter(), NoRequest)


def test_registered_route_openapi_builds_and_treats_request_as_the_request():
    """The generated endpoint's ``request: Request`` annotation is a string
    under postponed annotations; FastAPI must resolve it to the Request object,
    not document it as a body/query field (which made OpenAPI generation, and
    so MCP mounting, fail for every app with a custom route)."""
    from fastapi import APIRouter, FastAPI

    class ManagerWithPathParams:
        @custom_route(
            method="GET", path="/items/{item_id}/status", output_model=FetchOut
        )
        def status(self, item_id):
            return FetchOut(items=[item_id])

    router = APIRouter()
    assert register_custom_routes(router, ManagerWithPathParams) == 1
    app = FastAPI()
    app.include_router(router)

    operation = app.openapi()["paths"]["/items/{item_id}/status"]["get"]
    documented = [p["name"] for p in operation.get("parameters", [])]
    assert "request" not in documented
    assert "requestBody" not in operation


# A raw_body route may declare a larger body cap than the app's global one
# (BodySizeLimitMiddleware): a file upload, without loosening every other route.
_GLOBAL_CAP = 100
_UPLOAD_CAP = 1000


class _UploadManager:
    """An upload route with its own cap, and a raw route without one."""

    def __init__(self, requester_id=None, **_):
        self.requester_id = requester_id

    @custom_route(
        method="PUT",
        path="/upload",
        output_model=FetchOut,
        authentication_type="none",
        raw_body=True,
        expose_in=(ExposeIn.REST,),
        max_body_bytes=_UPLOAD_CAP,
    )
    async def upload(self, request):
        from zephyrex.lib.RequestBody import capped_body

        body = await capped_body(request, _UPLOAD_CAP, "Upload too large")
        return FetchOut(items=[str(len(body))])

    @custom_route(
        method="PUT",
        path="/plain",
        output_model=FetchOut,
        authentication_type="none",
        raw_body=True,
        expose_in=(ExposeIn.REST,),
    )
    async def plain(self, request):
        return FetchOut(items=[str(len(await request.body()))])


def _upload_client():
    from fastapi import APIRouter, FastAPI
    from fastapi.testclient import TestClient

    from zephyrex.lib.InboundSecurity import BodySizeLimitMiddleware

    router = APIRouter()
    register_custom_routes(router, _UploadManager)
    app = FastAPI()
    app.include_router(router)
    app.add_middleware(BodySizeLimitMiddleware, max_bytes=_GLOBAL_CAP)
    return TestClient(app)


def test_a_route_takes_a_body_past_the_global_cap_up_to_its_own():
    client = _upload_client()
    taken = client.put("/upload", content=b"x" * 500)
    assert taken.status_code == 200, taken.text
    assert taken.json() == {"items": ["500"]}
    assert client.put("/upload", content=b"x" * (_UPLOAD_CAP + 1)).status_code == 413
    # Every other route keeps the global cap.
    assert client.put("/plain", content=b"x" * 500).status_code == 413


def test_the_route_cap_holds_for_a_body_sent_without_a_length():
    client = _upload_client()

    def chunks(total):
        for _ in range(total // 50):
            yield b"x" * 50

    assert client.put("/upload", content=chunks(500)).status_code == 200
    assert client.put("/upload", content=chunks(_UPLOAD_CAP + 50)).status_code == 413
    assert client.put("/plain", content=chunks(500)).status_code == 413


@pytest.mark.parametrize(
    "options", [{"raw_body": False, "input_model": PromoteIn}, {"max_body_bytes": 0}]
)
def test_a_body_cap_is_a_positive_size_on_a_raw_body_route(options):
    settings = {"raw_body": True, "max_body_bytes": _UPLOAD_CAP, **options}
    with pytest.raises(ValueError, match="max_body_bytes"):

        @custom_route(
            method="PUT",
            path="/upload",
            output_model=FetchOut,
            expose_in=(ExposeIn.REST,),
            **settings,
        )
        def bad(self, request):
            return None


@pytest.mark.parametrize(
    "path", ["/upload", "/api/upload"], ids=["proxy-stripped", "full-path"]
)
def test_the_route_cap_is_found_under_a_root_path(path):
    """An app served under a root path (a proxy forwarding /api/... to it) is
    sent the path with or without the prefix; either finds the route's cap."""
    from fastapi import APIRouter, FastAPI
    from fastapi.testclient import TestClient

    from zephyrex.lib.InboundSecurity import BodySizeLimitMiddleware

    router = APIRouter()
    register_custom_routes(router, _UploadManager)
    app = FastAPI()
    app.include_router(router)
    app.add_middleware(BodySizeLimitMiddleware, max_bytes=_GLOBAL_CAP)
    # The proxy's prefix, as the server is given it (FastAPI 0.16x deprecates
    # FastAPI(root_path=...)).
    taken = TestClient(app, root_path="/api").put(path, content=b"x" * 500)
    assert taken.status_code == 200, taken.text


def test_a_bodiless_response_class_route_registers():
    """A route that builds its own 204 Response mounts: FastAPI refuses a
    response model on a bodiless status at boot, and the REST endpoint's
    ``-> Any`` must not be taken for one (sf-identity-47h: every app with
    auth_mfa or auth_session failed to boot)."""
    from fastapi import APIRouter, Response
    from fastapi.testclient import TestClient
    from fastapi import FastAPI

    from zephyrex.lib.CustomRoute import register_custom_routes

    class Gone:
        @custom_route(
            method="DELETE",
            path="/{id}",
            response_class=Response,
            status_code=204,
            authentication_type="none",
            expose_in=(ExposeIn.REST,),
        )
        def remove_route(self, id: str) -> Response:
            return Response(status_code=204)

    router = APIRouter()
    assert register_custom_routes(router, Gone) == 1
    [route] = router.routes
    assert getattr(route, "status_code", None) == 204
    assert getattr(route, "response_model", None) is None
