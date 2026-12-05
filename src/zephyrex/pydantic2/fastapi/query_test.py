# SPDX-License-Identifier: AGPL-3.0-or-later
"""Include tokens: normalized to distinct names, and capped per request."""

import pytest
from fastapi import HTTPException
from pydantic import BaseModel

from zephyrex.pydantic2.fastapi.query import (
    MAX_INCLUDE_TOKENS,
    _normalize_projection_values,
    _normalize_query_list,
    _validate_includes,
)


class ShelvedItemModel(BaseModel):
    id: str
    shelf_id: str


@pytest.mark.parametrize(
    "value",
    ["shelf, shelf,shelves,shelf", ["shelf", "shelf ", "shelves", "shelf"]],
    ids=["csv-string", "list"],
)
def test_normalize_projection_values_keeps_each_token_once(value):
    assert _normalize_projection_values(value) == ["shelf", "shelves"]


@pytest.mark.parametrize(
    "value",
    ["shelf,shelf, shelves", ["shelf,shelf", "shelves", "shelf"]],
    ids=["csv-string", "list-of-csv"],
)
def test_normalize_query_list_keeps_each_token_once(value):
    assert _normalize_query_list(value) == ["shelf", "shelves"]


def test_repeated_include_is_one_token_and_passes_validation():
    """Hundreds of copies of one valid include collapse to one token, which
    is neither over the cap nor invalid."""
    tokens = _normalize_query_list(["shelf"] * 300)
    assert tokens == ["shelf"]
    _validate_includes(tokens, ShelvedItemModel, "shelved_item")


def test_more_distinct_includes_than_the_cap_is_a_422():
    tokens = [f"relation_{i}" for i in range(MAX_INCLUDE_TOKENS + 1)]
    with pytest.raises(HTTPException) as exc:
        _validate_includes(tokens, ShelvedItemModel, "shelved_item")
    assert exc.value.status_code == 422
    assert exc.value.detail["max_includes"] == MAX_INCLUDE_TOKENS


def test_the_cap_counts_distinct_includes():
    """Duplicates of tokens within the cap are not counted again, so the
    request is judged on what it names: here one invalid include."""
    tokens = ["shelf", "bogus"] * MAX_INCLUDE_TOKENS
    with pytest.raises(HTTPException) as exc:
        _validate_includes(tokens, ShelvedItemModel, "shelved_item")
    assert exc.value.status_code == 422
    assert exc.value.detail["invalid_includes"] == ["bogus"]


# ---------------------------------------------------------------------------
# Include discovery is worked out once per committed registry
# ---------------------------------------------------------------------------


class ShelfModel(BaseModel):
    id: str
    name: str


class _Registry:
    """A registry as the include helpers read it: bound models, a commit
    flag and the schema object each commit builds."""

    def __init__(self, models):
        self.bound_models = list(models)
        self.committed = True
        self.gql = object()
        self.scans = 0

    def is_committed(self):
        return self.committed


class _CountingModels(list):
    def __init__(self, registry, models):
        super().__init__(models)
        self.registry = registry

    def __iter__(self):
        self.registry.scans += 1
        return super().__iter__()


def _counting_registry(models):
    registry = _Registry(models)
    registry.bound_models = _CountingModels(registry, models)
    return registry


def test_inverse_relations_found_as_before():
    from zephyrex.pydantic2.fastapi.query import inverse_relations

    relations = inverse_relations(ShelfModel, _Registry([ShelfModel, ShelvedItemModel]))
    assert relations == {
        "shelved_items": (ShelvedItemModel, "shelf_id", True),
        "shelved_item": (ShelvedItemModel, "shelf_id", False),
    }


def test_a_committed_registry_is_scanned_once():
    from zephyrex.pydantic2.fastapi.query import (
        _get_valid_includes_for_model,
        inverse_relations,
    )

    registry = _counting_registry([ShelfModel, ShelvedItemModel])
    first = inverse_relations(ShelfModel, registry)
    for _ in range(5):
        assert inverse_relations(ShelfModel, registry) is first
    assert registry.scans == 1
    includes = _get_valid_includes_for_model(ShelfModel, registry)
    assert {"shelved_items", "shelved_item"} <= includes
    assert _get_valid_includes_for_model(ShelfModel, registry) is includes


def test_an_uncommitted_registry_is_scanned_every_time():
    from zephyrex.pydantic2.fastapi.query import inverse_relations

    registry = _counting_registry([ShelfModel, ShelvedItemModel])
    registry.committed = False
    inverse_relations(ShelfModel, registry)
    inverse_relations(ShelfModel, registry)
    assert registry.scans == 2


def test_a_recommitted_registry_sees_its_new_models():
    """A model bound late unlocks the registry; the next commit builds a new
    schema, and what was remembered under the old one is dropped."""
    from zephyrex.pydantic2.fastapi.query import (
        _get_valid_includes_for_model,
        inverse_relations,
    )

    registry = _Registry([ShelfModel])
    assert inverse_relations(ShelfModel, registry) == {}
    assert "shelved_items" not in _get_valid_includes_for_model(ShelfModel, registry)
    registry.bound_models.append(ShelvedItemModel)
    registry.gql = object()  # what a re-commit does
    assert "shelved_items" in inverse_relations(ShelfModel, registry)
    assert "shelved_items" in _get_valid_includes_for_model(ShelfModel, registry)


def test_models_are_remembered_apart():
    from zephyrex.pydantic2.fastapi.query import inverse_relations

    registry = _Registry([ShelfModel, ShelvedItemModel])
    assert inverse_relations(ShelfModel, registry)
    assert inverse_relations(ShelvedItemModel, registry) == {}


def test_an_unknown_include_is_still_refused_from_the_memo():
    registry = _Registry([ShelfModel, ShelvedItemModel])
    _validate_includes(["shelved_items"], ShelfModel, "shelf", registry)
    for _ in range(2):
        with pytest.raises(HTTPException) as refused:
            _validate_includes(["secrets"], ShelfModel, "shelf", registry)
        assert refused.value.status_code == 422
