# SPDX-License-Identifier: AGPL-3.0-or-later
"""A plain ``?<field>=`` on a generated LIST filters, or is refused.

Regression (SF Domain): the LIST query model took a plain ``?<field>=`` only
for str, int, float and bool fields. On a Literal, enum, Decimal, UUID or
date field the parameter was dropped silently, so ``?period=month`` returned
every period: a client asking for some rows got all of them. ``?field__eq=``
worked.

Now a plain ``?<field>=`` filters on every scalar type, its value checked
against the field's type (a value outside a Literal is a 422 that lists the
allowed ones). A bare parameter naming a field the LIST cannot filter by (a
list, a dict, a relation, a write-only field) is a 422 naming it, never a
silent drop. A parameter that names no field (a cache-buster) is still
ignored, and a custom route takes its own parameters as before: only the
generated LIST checks."""

import enum
import os
import tomllib
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import (
    Any,
    Dict,
    Iterator,
    List,
    Literal,
    Optional,
    Tuple,
    Type,
    cast,
    get_args,
    get_origin,
)

import pytest
from fastapi.routing import APIRoute, iter_route_contexts

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.rota.EXT_Rota import EXT_Rota
from zephyrex.lib.Environment import env
from zephyrex.lib.TypeUnions import is_union, non_none_args
from zephyrex.testing.factories import create_user

EXTENSIONS_DIR = Path(__file__).resolve().parents[2] / "extensions"

# Extensions whose models carry Literal or enum fields on a mounted LIST.
LOADED = [
    "agreements",
    "attachments",
    "auth_invitations",
    "book",
    "calendar",
    "conversations",
    "payment",
    "rooms",
]

RESERVED = {
    "include",
    "fields",
    "offset",
    "limit",
    "page",
    "page_size",
    "pageSize",
    "sort_by",
    "sort_order",
    "cursor",
}

MONDAY = date(2026, 6, 1)


# -- A concrete filter, on real rows, and a custom route -----------------------


class TestRotaPlainFilters(ExtensionServerMixin):
    """``RotaModel.starts_on`` is a date: before, ``?starts_on=`` was dropped
    and the LIST returned every rota."""

    extension_class = EXT_Rota

    @staticmethod
    def _headers(user: Any) -> Dict[str, str]:
        return {"Authorization": f"Bearer {user.jwt}"}

    @pytest.fixture(scope="class")
    def rotas(self, server) -> Dict[str, Any]:
        owner = create_user(server)
        made = {}
        for name, start in (("first", MONDAY), ("second", MONDAY + timedelta(7))):
            response = server.post(
                "/v1/rota",
                json={
                    "rota": {
                        "name": name,
                        "cycle_days": 2,
                        "starts_on": start.isoformat(),
                    }
                },
                headers=self._headers(owner),
            )
            assert response.status_code == 201, response.text
            made[name] = response.json()["rota"]["id"]
        return {"owner": owner, **made}

    def _ids(self, server, rotas, params: Dict[str, Any]) -> List[str]:
        response = server.get(
            "/v1/rota", params=params, headers=self._headers(rotas["owner"])
        )
        assert response.status_code == 200, response.text
        return sorted(row["id"] for row in response.json()["rotas"])

    def test_a_plain_date_filter_returns_only_its_rows(self, server, rotas):
        assert self._ids(server, rotas, {"starts_on": MONDAY.isoformat()}) == [
            rotas["first"]
        ]
        assert self._ids(server, rotas, {}) == sorted([rotas["first"], rotas["second"]])

    @pytest.mark.parametrize("given", ["not-a-date", "2026-6-1", "2026-06-1"])
    def test_a_date_not_in_iso_form_is_a_422(self, server, rotas, given):
        """The parser takes only YYYY-MM-DD, the form the column holds, so a
        date without leading zeros is refused rather than missing the row."""
        response = server.get(
            "/v1/rota",
            params={"starts_on": given},
            headers=self._headers(rotas["owner"]),
        )
        assert response.status_code == 422, response.text

    def test_after_takes_a_browser_timestamp(self, server, rotas):
        """``toISOString()`` ends in ``Z``: before, that value was compared
        with the column as text and found nothing."""
        hour_ago = datetime.now(timezone.utc) - timedelta(hours=1)
        assert self._ids(
            server,
            rotas,
            {"created_at__after": hour_ago.strftime("%Y-%m-%dT%H:%M:%SZ")},
        ) == sorted([rotas["first"], rotas["second"]])
        later = (datetime.now(timezone.utc) + timedelta(hours=1)).astimezone(
            timezone(-timedelta(hours=6))
        )
        assert self._ids(server, rotas, {"created_at__after": later.isoformat()}) == []

    @pytest.mark.parametrize(
        "params,expected",
        [
            ({"starts_on__eq": "2026-06-01"}, ["first"]),
            ({"starts_on__on": "2026-06-01"}, ["first"]),
            ({"starts_on__on": "2026-06-01T10:00:00Z"}, ["first"]),
            ({"starts_on__before": "2026-06-08"}, ["first"]),
            ({"starts_on__after": "2026-06-01"}, ["second"]),
            (
                {"starts_on__after": "2026-06-07", "starts_on__before": "2026-06-09"},
                ["second"],
            ),
            ({"starts_on__before": "2026-06-01"}, []),
        ],
    )
    def test_a_date_field_compares_as_its_day(self, server, rotas, params, expected):
        """``starts_on`` holds ``YYYY-MM-DD`` text. Before, the operators
        compared it with a datetime window: "2026-06-01" sorts before
        "2026-06-01 00:00:00", so ``__eq`` missed the day's own row and
        ``__before`` took the bound's own day."""
        assert self._ids(server, rotas, params) == sorted(
            rotas[name] for name in expected
        )

    @pytest.mark.parametrize("op", ["eq", "on", "before", "after"])
    def test_an_unparseable_day_is_a_422_naming_the_field(self, server, rotas, op):
        response = server.get(
            "/v1/rota",
            params={f"starts_on__{op}": "2026-06-31"},
            headers=self._headers(rotas["owner"]),
        )
        assert response.status_code == 422, response.text
        assert response.json()["detail"]["invalid_fields"] == ["starts_on"]

    @pytest.mark.parametrize("given", ["yesterday", "2026-13-01T00:00:00Z"])
    def test_an_unparseable_timestamp_is_a_422_naming_the_field(
        self, server, rotas, given
    ):
        response = server.get(
            "/v1/rota",
            params={"created_at__after": given},
            headers=self._headers(rotas["owner"]),
        )
        assert response.status_code == 422, response.text
        assert response.json()["detail"]["invalid_fields"] == ["created_at"]

    def test_a_parameter_naming_no_field_is_still_ignored(self, server, rotas):
        assert self._ids(server, rotas, {"_": "1733580000"}) == sorted(
            [rotas["first"], rotas["second"]]
        )

    def test_a_custom_route_takes_field_named_parameters_as_before(self, server, rotas):
        """The schedule route is custom: ``cycle_days``, ``starts_on`` and
        ``name`` are RotaModel fields, not its parameters, and are ignored."""
        response = server.get(
            f"/v1/rotas/{rotas['first']}/schedule",
            params={
                "start": MONDAY.isoformat(),
                "days": 3,
                "cycle_days": "9",
                "starts_on": "not-a-date",
                "name": "x",
            },
            headers=self._headers(rotas["owner"]),
        )
        assert response.status_code == 200, response.text


# -- Every mounted LIST --------------------------------------------------------


def _with_dependencies(names: List[str]) -> List[str]:
    """``names`` and the extensions they need (not optional)."""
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

    from zephyrex.pydantic2.sqlalchemy import prepare_test_registry
    from zephyrex.testing.apps import build_for
    from zephyrex.testing.fixtures import CORE_COMPANION_EXTENSIONS

    prepare_test_registry()
    names = _with_dependencies(LOADED)
    names += [c for c in CORE_COMPANION_EXTENSIONS if c not in names]
    worker = os.environ.get("PYTEST_XDIST_WORKER", "")
    app = build_for(
        request, db_prefix=f"test.plainfilter.{worker}", extensions=",".join(names)
    )
    yield TestClient(app)


def _root(wide: Any) -> Dict[str, str]:
    from zephyrex.logic.BLL_Auth import UserManager

    token = UserManager.generate_jwt_token(
        user_id=env("ROOT_ID"),
        email="root@example.com",
        model_registry=wide.app.state.model_registry,
    )
    return {"Authorization": f"Bearer {token}"}


def _listed_model(route: APIRoute) -> Optional[Type[Any]]:
    """The model a generated LIST route answers, from its response model."""
    plural = route.response_model
    for info in getattr(plural, "model_fields", {}).values():
        for arg in get_args(info.annotation) or ():
            for candidate in get_args(arg) or (arg,):
                if getattr(candidate, "model_fields", None):
                    return candidate  # type: ignore[no-any-return]
    return None


def _query_model(route: APIRoute) -> Optional[Type[Any]]:
    """The route's LIST query model (its ``query_params`` dependency)."""
    hints = getattr(route.endpoint, "__annotations__", {})
    model = hints.get("query_params")
    if not getattr(model, "model_fields", None):
        return None
    return cast(Type[Any], model)


def _list_routes(wide: Any) -> List[Tuple[str, APIRoute]]:
    """Every top-level generated LIST route. Under FastAPI 0.142 ``app.routes``
    holds the included routers, not their routes, so a walk over it reached
    nothing and passed vacuously: the effective routes come from
    ``iter_route_contexts``. Fewer than the loaded extensions mount fails
    with what the app does hold, so a walk never passes by walking nothing."""
    found = []
    seen: List[str] = []
    for context in iter_route_contexts(wide.app.routes):
        route = context.route
        path: str = context.path or str(getattr(route, "path", ""))
        name = getattr(route, "name", None) or getattr(
            getattr(route, "endpoint", None), "__name__", ""
        )
        seen.append(
            f"{type(route).__name__} {path} {name} "
            f"{sorted(getattr(route, 'methods', None) or [])} "
            f"{getattr(route, 'response_model', None)}"
        )
        if not isinstance(route, APIRoute) or "GET" not in (route.methods or set()):
            continue
        if name != "list_resources" or "{" in path:
            continue
        found.append((path, route))
    # Named routes of the loaded extensions, so the walk is known to reach them.
    paths = {path for path, _ in found}
    expected = {"/v1/book", "/v1/conversation", "/v1/payment", "/v1/invitation"}
    assert (
        expected <= paths and len(found) >= 20
    ), f"LIST routes reached: {sorted(paths)}; the app holds:\n" + "\n".join(seen[:60])
    return found


def _lists(wide: Any) -> List[Tuple[str, Type[Any]]]:
    """(path, model) for every top-level generated LIST route."""
    found = []
    unread = []
    for path, route in _list_routes(wide):
        model = _listed_model(route)
        if model is None:
            unread.append(f"{path} {route.response_model}")
        else:
            found.append((path, model))
    assert found, "no LIST route's model could be read:\n" + "\n".join(unread[:30])
    return found


def _choices(annotation: Any) -> Optional[List[Any]]:
    """The allowed values of a Literal or enum field (Optional of one too)."""
    if is_union(annotation):
        members = non_none_args(annotation)
        if len(members) != 1:
            return None
        annotation = members[0]
    if get_origin(annotation) is Literal:
        return [getattr(a, "value", a) for a in get_args(annotation)]
    if isinstance(annotation, type) and issubclass(annotation, enum.Enum):
        return [member.value for member in annotation]
    return None


def _choice_fields(wide: Any) -> List[Tuple[str, str, str, List[Any]]]:
    found = []
    for path, model in _lists(wide):
        for name, info in model.model_fields.items():
            if info.exclude or name in RESERVED:
                continue
            choices = _choices(info.annotation)
            if choices:
                found.append((path, model.__name__, name, choices))
    return found


@pytest.fixture
def seen(monkeypatch) -> List[Dict[str, Any]]:
    """Every params dict the managers' shared query is called with."""
    from zephyrex.logic.AbstractLogicManager import AbstractBLLManager

    calls: List[Dict[str, Any]] = []
    original = AbstractBLLManager._query

    def spy(self: Any, **kwargs: Any) -> Any:
        calls.append(dict(kwargs.get("params") or {}))
        return original(self, **kwargs)

    monkeypatch.setattr(AbstractBLLManager, "_query", spy)
    return calls


def test_a_plain_choice_filter_reaches_the_query_on_every_list(wide, seen) -> None:
    fields = _choice_fields(wide)
    assert fields, "no mounted LIST has a Literal or enum field"

    headers = _root(wide)
    wrong: List[str] = []
    for path, model, field, choices in fields:
        value = choices[0]
        seen.clear()
        response = wide.get(path, params={field: str(value)}, headers=headers)
        reached = [call.get(field) for call in seen if field in call]
        if (
            response.status_code != 200
            or not reached
            or reached != [value] * len(reached)
        ):
            wrong.append(
                f"{model} {path}?{field}={value} -> {response.status_code} {reached}"
            )
    assert wrong == []


@pytest.fixture
def built(monkeypatch) -> List[Tuple[Dict[str, Any], int]]:
    """Every criteria dict the managers turn into filters, with how many
    filters each produced."""
    from zephyrex.logic.AbstractLogicManager import AbstractBLLManager

    calls: List[Tuple[Dict[str, Any], int]] = []
    original = AbstractBLLManager.build_search_filters

    def spy(self: Any, search_params: Dict[str, Any]) -> Any:
        result = original(self, search_params)
        calls.append((dict(search_params), len(result)))
        return result

    monkeypatch.setattr(AbstractBLLManager, "build_search_filters", spy)
    return calls


@pytest.mark.parametrize("op", ["eq", "neq", "in"])
def test_an_operator_on_a_choice_field_filters_on_every_list(
    wide, built, seen, op
) -> None:
    """Before, a Literal or enum field was in no category, so
    ``?<field>__eq=`` produced no filter and the LIST returned every row.

    A manager whose methods a hook wraps calls the ``build_search_filters``
    the wrapper captured, which the class-level spy does not see (sf-http-34:
    ProviderInstance, Session, Book). For those the criterion must reach the
    manager's query intact; choice_filter_test proves the manager turns it
    into a filter, and the 422 below proves it is checked."""
    fields = [
        f
        for f in _choice_fields(wide)
        if all(isinstance(c, str) for c in f[3])
        or all(isinstance(c, int) and not isinstance(c, bool) for c in f[3])
    ]
    assert fields, "no mounted LIST has a Literal or enum field"

    headers = _root(wide)
    wrong: List[str] = []
    for path, model, field, choices in fields:
        built.clear()
        seen.clear()
        response = wide.get(
            path, params={f"{field}__{op}": str(choices[0])}, headers=headers
        )
        applied = [count for params, count in built if field in params]
        reached = [
            call[field]
            for call in seen
            if isinstance(call.get(field), dict) and op in call[field]
        ]
        filtered = (applied and 0 not in applied) or (not built and reached)
        if response.status_code != 200 or not filtered:
            wrong.append(
                f"{model} {path}?{field}__{op} -> {response.status_code} {applied}"
                f" criteria={[sorted(p) for p, _ in built]} body={response.text[:300]}"
            )
        refused = wide.get(
            path, params={f"{field}__{op}": "zz-not-one-of-them"}, headers=headers
        )
        if refused.status_code != 422 or str(choices[0]) not in refused.text:
            wrong.append(
                f"{model} {path}?{field}__{op}=zz -> {refused.status_code}"
                f" {refused.text[:300]}"
            )
    assert not wrong, "\n".join(wrong)


def test_a_value_outside_the_choices_is_a_422_listing_them(wide) -> None:
    headers = _root(wide)
    wrong: List[str] = []
    for path, model, field, choices in _choice_fields(wide):
        response = wide.get(path, params={field: "zz-not-one-of-them"}, headers=headers)
        if response.status_code != 422 or str(choices[0]) not in response.text:
            wrong.append(f"{model} {path}?{field}= -> {response.status_code}")
    assert wrong == []


def test_a_field_the_list_cannot_filter_by_is_a_422_naming_it(wide) -> None:
    headers = _root(wide)
    cases: List[Tuple[str, str, str]] = []
    for path, route in _list_routes(wide):
        model, query = _listed_model(route), _query_model(route)
        if model is None or query is None:
            continue
        for name in model.model_fields:
            if name not in query.model_fields and name not in RESERVED:
                cases.append((path, model.__name__, name))
    assert cases, "no LIST route has a field it cannot filter by"

    wrong: List[str] = []
    for path, model_name, field in cases:
        response = wide.get(path, params={field: "x"}, headers=headers)
        detail = response.json().get("detail") if response.content else None
        if response.status_code != 422 or not (
            isinstance(detail, dict) and field in detail.get("invalid_fields", [])
        ):
            wrong.append(f"{model_name} {path}?{field}= -> {response.status_code}")
    assert wrong == []


def test_a_parameter_naming_no_field_is_ignored_on_every_list(wide) -> None:
    headers = _root(wide)
    wrong = []
    for path, model in _lists(wide):
        response = wide.get(
            path, params={f"zz_{uuid.uuid4().hex[:6]}": "1"}, headers=headers
        )
        if response.status_code != 200:
            wrong.append(f"{model.__name__} {path} -> {response.status_code}")
    assert wrong == []
