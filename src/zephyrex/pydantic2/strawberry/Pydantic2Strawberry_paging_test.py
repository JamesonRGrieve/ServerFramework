# SPDX-License-Identifier: AGPL-3.0-or-later
"""Generated GraphQL list and navigation fields: the page a client may ask
for, the filter it names, and the field ACL on every row it reaches.

- A list field's ``limit`` went to the manager unchecked: any size, and a
  negative one is no limit at all to SQLite. It is now held to REST's
  ``1..MAX_PAGE_SIZE`` and a non-negative offset, refused otherwise.
- The ``filter`` argument was declared and never applied, so a filtered
  query answered every row. A filter on a field the requester may not read
  is refused (its matches would tell its value).
- Field ACL ran on top-level results only: a restricted field was hidden
  from ``{ child(id) { secret } }`` but answered through
  ``{ parent { children { secret } } }`` and ``{ child { parent { secret } } }``.
- A one-parent reverse navigation fetched every child row, then sliced.
- A many-parent reverse navigation still did: one batched query returned
  every child of every parent, paged in memory. Each parent's page is now
  chosen by the query (``per_partition``).
"""

import asyncio
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Sequence

import pytest
from graphql import GraphQLError
from pydantic import BaseModel, Field

from zephyrex.lib.FieldACL import requires
from zephyrex.pydantic2.fastapi.limits import MAX_PAGE_SIZE
from zephyrex.pydantic2.registry import ModelRegistry
from zephyrex.pydantic2.strawberry.manager import GraphQLManager

SECRET = "paging.read_secret"

# A page when the query names none (REST's default too).
DEFAULT_PAGE_SIZE = 100


class VaultModel(BaseModel):
    id: str
    name: str
    secret: str = Field("", json_schema_extra=requires(SECRET))


class DrawerModel(BaseModel):
    id: str
    name: str
    vault_id: Optional[str] = None
    secret: str = Field("", json_schema_extra=requires(SECRET))


class _Info:
    def __init__(self, context: Dict[str, Any]) -> None:
        self.context = context


def _matches(row: BaseModel, comparison: Any) -> bool:
    value = getattr(row, comparison.field_name)
    op = comparison.operator
    if op == "in":
        return bool(value in comparison.value)
    if op == "eq":
        return bool(value == comparison.value)
    if op == "contains":
        return bool(comparison.value in value)
    raise AssertionError(f"unexpected operator {op}")


def _manager_for(model, rows: Sequence[BaseModel], log: List[dict], granted: bool):
    class FakeManager:
        Model = model

        def __init__(self, model_registry=None, requester_id=None):
            self.requester = SimpleNamespace(
                id=requester_id, has_permission=lambda permission: granted
            )

        def list(
            self, filters=None, limit=None, offset=None, per_partition=None, **kwargs
        ):
            entry: dict = {
                "filters": filters or [],
                "limit": limit,
                "offset": offset,
                "per_partition": per_partition,
                "sort_by": kwargs.get("sort_by"),
                "sort_order": kwargs.get("sort_order"),
            }
            log.append(entry)
            found = [r for r in rows if all(_matches(r, c) for c in filters or [])]
            if per_partition is not None:
                # The database's window: each partition's own page.
                field, each, skipped = per_partition
                seen: Dict[Any, int] = {}
                paged = []
                for row in found:
                    n = seen[getattr(row, field)] = seen.get(getattr(row, field), 0) + 1
                    if skipped < n <= skipped + each:
                        paged.append(row)
                found = paged
            start = offset or 0
            found = found[start : start + limit] if limit is not None else found[start:]
            entry["returned"] = len(found)
            return found

    return FakeManager


def _fields(row: Any) -> dict:
    return row if isinstance(row, dict) else row.model_dump()


def _hidden(row: Any, model) -> bool:
    """The restricted field is answered as null on a row Strawberry can
    still read: a model instance, by attribute. A dict (what REST's filter
    returns) resolved every field to an AttributeError, so the whole row
    came back null."""
    return isinstance(row, model) and row.id and row.secret is None


def _graphql(
    vaults: List[VaultModel], drawers: List[DrawerModel], granted: bool = False
):
    log: List[dict] = []
    vault_manager = _manager_for(VaultModel, vaults, log, granted)
    drawer_manager = _manager_for(DrawerModel, drawers, log, granted)
    registry = ModelRegistry()
    registry.bind(VaultModel)
    registry.bind(DrawerModel)
    registry._locked = True
    registry.model_relationships = [
        (VaultModel, VaultModel, None, vault_manager),
        (DrawerModel, DrawerModel, None, drawer_manager),
    ]
    return GraphQLManager(registry), vault_manager, drawer_manager, log


def _drawers_of(graphql: GraphQLManager):
    return graphql._create_reverse_navigation_resolver(
        VaultModel, DrawerModel, "vault", "drawers"
    )


def _vault_of(graphql: GraphQLManager):
    return graphql._create_forward_navigation_resolver(VaultModel, "vault", Any)


INFO = {"requester_id": "req-1"}

# -- list fields -------------------------------------------------------------


def _list_resolver(graphql: GraphQLManager, manager_class):
    filter_type = graphql._create_filter_type_from_model(DrawerModel)
    graphql._add_list_query_resolver("drawers", Any, manager_class, filter_type)
    field = graphql._query_fields["drawers"]

    def make_filter(**given):
        # Every filter field named, as GraphQL hands the resolver an input.
        return filter_type(
            **{**{name: None for name in filter_type.__annotations__}, **given}
        )

    return field.base_resolver.wrapped_func, make_filter


@pytest.mark.parametrize("limit", [0, -1, MAX_PAGE_SIZE + 1])
def test_a_list_page_out_of_range_is_refused(limit):
    graphql, _, drawers, log = _graphql([], [])
    resolver, _ = _list_resolver(graphql, drawers)
    with pytest.raises(GraphQLError, match="limit must be between"):
        asyncio.run(resolver(limit=limit, info=_Info(dict(INFO))))
    assert log == []


def test_a_negative_offset_is_refused():
    graphql, _, drawers, log = _graphql([], [])
    resolver, _ = _list_resolver(graphql, drawers)
    with pytest.raises(GraphQLError, match="offset"):
        asyncio.run(resolver(offset=-1, info=_Info(dict(INFO))))
    assert log == []


@pytest.mark.parametrize(
    "limit,expected",
    [(None, DEFAULT_PAGE_SIZE), (1, 1), (MAX_PAGE_SIZE, MAX_PAGE_SIZE)],
)
def test_a_list_page_in_range_reaches_the_manager(limit, expected):
    graphql, _, drawers, log = _graphql([], [])
    resolver, _ = _list_resolver(graphql, drawers)
    asyncio.run(resolver(limit=limit, info=_Info(dict(INFO))))
    assert log[0]["limit"] == expected


def test_a_list_filter_filters():
    rows = [DrawerModel(id=f"d{i}", name=f"drawer {i}") for i in range(3)]
    graphql, _, drawers, log = _graphql([], rows)
    resolver, filter_type = _list_resolver(graphql, drawers)
    result = asyncio.run(
        resolver(filter=filter_type(name_equals="drawer 1"), info=_Info(dict(INFO)))
    )
    assert [_fields(r)["id"] for r in result] == ["d1"]
    result = asyncio.run(
        resolver(filter=filter_type(name_contains="drawer"), info=_Info(dict(INFO)))
    )
    assert len(result) == 3


@pytest.mark.parametrize("order", [None, "desc", "ASC"])
def test_a_list_is_sorted_by_the_field_it_names(order):
    """SFO #39: a list field takes sortBy and sortOrder, as REST's sort_by
    and sort_order."""
    graphql, _, drawers, log = _graphql([], [])
    resolver, _ = _list_resolver(graphql, drawers)
    asyncio.run(resolver(sort_by="name", sort_order=order, info=_Info(dict(INFO))))
    assert log[0]["sort_by"] == "name"
    assert log[0]["sort_order"] == (order or "asc").lower()


def test_a_list_names_no_order_unless_asked():
    graphql, _, drawers, log = _graphql([], [])
    resolver, _ = _list_resolver(graphql, drawers)
    asyncio.run(resolver(info=_Info(dict(INFO))))
    assert log[0]["sort_by"] is None and log[0]["sort_order"] is None


@pytest.mark.parametrize(
    "sort_by,sort_order,refusal",
    [
        ("nope", None, "Cannot sort by nope"),
        ("name", "sideways", "sortOrder is asc or desc"),
        (None, "desc", "sortOrder needs sortBy"),
    ],
)
def test_an_order_rest_would_refuse_is_refused(sort_by, sort_order, refusal):
    graphql, _, drawers, log = _graphql([], [])
    resolver, _ = _list_resolver(graphql, drawers)
    with pytest.raises(GraphQLError, match=refusal):
        asyncio.run(
            resolver(sort_by=sort_by, sort_order=sort_order, info=_Info(dict(INFO)))
        )
    assert log == []


def test_sorting_by_a_field_the_requester_may_not_read_is_refused():
    """The order of the rows would tell the restricted field's values."""
    graphql, _, drawers, log = _graphql([], [])
    resolver, _ = _list_resolver(graphql, drawers)
    with pytest.raises(GraphQLError, match="Cannot sort by secret"):
        asyncio.run(resolver(sort_by="secret", info=_Info(dict(INFO))))
    assert log == []


def test_sorting_by_a_restricted_field_is_allowed_to_who_may_read_it():
    graphql, _, drawers, log = _graphql([], [], granted=True)
    resolver, _ = _list_resolver(graphql, drawers)
    asyncio.run(resolver(sort_by="secret", info=_Info(dict(INFO))))
    assert log[0]["sort_by"] == "secret"


def test_a_filter_on_a_field_the_requester_may_not_read_is_refused():
    rows = [DrawerModel(id="d0", name="d", secret="hunter2")]
    graphql, _, drawers, log = _graphql([], rows)
    resolver, filter_type = _list_resolver(graphql, drawers)
    with pytest.raises(GraphQLError, match="Cannot filter on secret"):
        asyncio.run(
            resolver(
                filter=filter_type(secret_equals="hunter2"), info=_Info(dict(INFO))
            )
        )
    assert log == []


def test_a_filter_on_a_restricted_field_is_allowed_to_who_may_read_it():
    rows = [DrawerModel(id="d0", name="d", secret="hunter2")]
    graphql, _, drawers, _ = _graphql([], rows, granted=True)
    resolver, filter_type = _list_resolver(graphql, drawers)
    result = asyncio.run(
        resolver(filter=filter_type(secret_equals="hunter2"), info=_Info(dict(INFO)))
    )
    assert [_fields(r)["id"] for r in result] == ["d0"]


def test_a_list_field_hides_restricted_fields():
    rows = [DrawerModel(id="d0", name="d", secret="hunter2")]
    graphql, _, drawers, _ = _graphql([], rows)
    resolver, _ = _list_resolver(graphql, drawers)
    result = asyncio.run(resolver(info=_Info(dict(INFO))))
    assert _hidden(result[0], DrawerModel)


# -- reverse navigation --------------------------------------------------------


def test_one_parents_children_are_paged_by_the_query():
    vault = VaultModel(id="v0", name="v")
    drawers = [DrawerModel(id=f"d{i}", name="d", vault_id="v0") for i in range(5000)]
    graphql, _, _, log = _graphql([vault], drawers)
    result = asyncio.run(_drawers_of(graphql)(vault, _Info(dict(INFO)), 2, 1))
    assert [_fields(r)["id"] for r in result] == ["d1", "d2"]
    assert log[0]["per_partition"] == ("vault_id", 2, 1)
    assert log[0]["returned"] == 2


def test_one_parents_children_default_to_one_page():
    vault = VaultModel(id="v0", name="v")
    drawers = [DrawerModel(id=f"d{i}", name="d", vault_id="v0") for i in range(5000)]
    graphql, _, _, log = _graphql([vault], drawers)
    result = asyncio.run(_drawers_of(graphql)(vault, _Info(dict(INFO))))
    assert len(result) == DEFAULT_PAGE_SIZE
    assert log[0]["per_partition"] == ("vault_id", DEFAULT_PAGE_SIZE, 0)


@pytest.mark.parametrize(
    "limit,offset", [(0, 0), (-1, 0), (None, 0), (MAX_PAGE_SIZE + 1, 0), (1, -1)]
)
def test_a_navigation_page_out_of_range_is_refused(limit, offset):
    vault = VaultModel(id="v0", name="v")
    graphql, _, _, log = _graphql([vault], [])
    if limit is None:
        # An explicit null is the default page, not "every child".
        result = asyncio.run(_drawers_of(graphql)(vault, _Info(dict(INFO)), None, 0))
        assert result == []
        assert log[0]["per_partition"] == ("vault_id", DEFAULT_PAGE_SIZE, 0)
        return
    with pytest.raises(GraphQLError):
        asyncio.run(_drawers_of(graphql)(vault, _Info(dict(INFO)), limit, offset))
    assert log == []


def test_many_parents_children_are_paged_by_the_query():
    vaults = [VaultModel(id=f"v{i}", name="v") for i in range(3)]
    drawers = [
        DrawerModel(id=f"d{i}", name="d", vault_id=f"v{i % 3}") for i in range(3000)
    ]
    graphql, _, _, log = _graphql(vaults, drawers)
    resolver = _drawers_of(graphql)
    info = _Info(dict(INFO))

    async def run():
        return await asyncio.gather(*(resolver(v, info, 2, 1) for v in vaults))

    results = asyncio.run(run())
    assert [[_fields(r)["id"] for r in rows] for rows in results] == [
        ["d3", "d6"],
        ["d4", "d7"],
        ["d5", "d8"],
    ]
    assert len(log) == 1  # one batch
    assert log[0]["per_partition"] == ("vault_id", 2, 1)
    assert log[0]["returned"] == 6  # each page, not all 3000 children


def test_many_parents_children_hide_restricted_fields():
    vaults = [VaultModel(id=f"v{i}", name="v") for i in range(3)]
    drawers = [
        DrawerModel(id=f"d{i}", name="d", vault_id=f"v{i % 3}", secret="hunter2")
        for i in range(6)
    ]
    graphql, _, _, log = _graphql(vaults, drawers)
    resolver = _drawers_of(graphql)
    info = _Info(dict(INFO))

    async def run():
        return await asyncio.gather(*(resolver(v, info) for v in vaults))

    results = asyncio.run(run())
    assert len(log) == 1  # still one batch
    assert [[_fields(r)["id"] for r in rows] for rows in results] == [
        ["d0", "d3"],
        ["d1", "d4"],
        ["d2", "d5"],
    ]
    for rows in results:
        for row in rows:
            assert _hidden(row, DrawerModel)


def test_one_parents_children_hide_restricted_fields():
    vault = VaultModel(id="v0", name="v")
    drawers = [DrawerModel(id="d0", name="d", vault_id="v0", secret="hunter2")]
    graphql, _, _, _ = _graphql([vault], drawers)
    result = asyncio.run(_drawers_of(graphql)(vault, _Info(dict(INFO))))
    assert _hidden(result[0], DrawerModel)


def test_children_show_restricted_fields_to_who_may_read_them():
    vault = VaultModel(id="v0", name="v")
    drawers = [DrawerModel(id="d0", name="d", vault_id="v0", secret="hunter2")]
    graphql, _, _, _ = _graphql([vault], drawers, granted=True)
    result = asyncio.run(_drawers_of(graphql)(vault, _Info(dict(INFO))))
    assert _fields(result[0])["secret"] == "hunter2"


# -- forward navigation ----------------------------------------------------------


def test_a_referenced_row_hides_restricted_fields():
    vault = VaultModel(id="v0", name="v", secret="hunter2")
    drawer = DrawerModel(id="d0", name="d", vault_id="v0")
    graphql, _, _, _ = _graphql([vault], [drawer])
    result = asyncio.run(_vault_of(graphql)(drawer, _Info(dict(INFO))))
    assert _fields(result)["id"] == "v0"
    assert _hidden(result, VaultModel)


def test_a_referenced_row_shows_restricted_fields_to_who_may_read_them():
    vault = VaultModel(id="v0", name="v", secret="hunter2")
    drawer = DrawerModel(id="d0", name="d", vault_id="v0")
    graphql, _, _, _ = _graphql([vault], [drawer], granted=True)
    result = asyncio.run(_vault_of(graphql)(drawer, _Info(dict(INFO))))
    assert _fields(result)["secret"] == "hunter2"


# -- fail closed -------------------------------------------------------------------


def test_a_broken_field_acl_import_fails_closed(monkeypatch):
    import sys

    graphql, _, drawers, _ = _graphql([], [])
    monkeypatch.setitem(sys.modules, "zephyrex.lib.FieldACL", None)
    with pytest.raises(ImportError):
        graphql._apply_field_acl(
            drawers(requester_id="req-1"), [DrawerModel(id="d0", name="d")]
        )


def test_a_hidden_field_is_masked_under_the_mask_sentinel(monkeypatch):
    monkeypatch.setenv("FIELD_ACL_SENTINEL", "mask")
    rows = [DrawerModel(id="d0", name="d", secret="hunter2")]
    graphql, _, drawers, _ = _graphql([], rows)
    resolver, _ = _list_resolver(graphql, drawers)
    result = asyncio.run(resolver(info=_Info(dict(INFO))))
    assert isinstance(result[0], DrawerModel)
    assert result[0].secret == "***"
    assert result[0].name == "d"


def test_the_stored_row_is_not_changed():
    # model_copy: the manager's (possibly cached) row keeps its value.
    row = DrawerModel(id="d0", name="d", secret="hunter2")
    graphql, _, drawers, _ = _graphql([], [row])
    resolver, _ = _list_resolver(graphql, drawers)
    asyncio.run(resolver(info=_Info(dict(INFO))))
    assert row.secret == "hunter2"
