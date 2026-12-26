# SPDX-License-Identifier: AGPL-3.0-or-later
"""A row's conversion to its model skips the per-column calls that hand a
value back unchanged, and gives what converting every column gave."""

import enum
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from pydantic import BaseModel

from zephyrex.database.AbstractDatabaseEntity import (
    _cached_type_hints,
    _convert_based_on_type_hint,
    _field_kinds,
    _process_nested_objects,
)
from zephyrex.lib.RequestContext import clear_request_context, set_request_user
from zephyrex.pydantic2.registry_utils import obj_to_dict


class _Colour(enum.Enum):
    RED = "red"


class _Child(BaseModel):
    name: str


class _Row(BaseModel):
    id: str
    count: int
    ratio: Optional[float]
    flag: bool
    anything: Any
    at: Optional[datetime]
    colour: Optional[_Colour]
    tags: List[str]
    meta: Dict[str, Any]
    child: Optional[_Child]
    children: List[_Child]


def _every_column(data: Dict[str, Any], cls: type) -> Dict[str, Any]:
    hints = _cached_type_hints(cls)
    return {
        key: (_convert_based_on_type_hint(value, hints[key]) if key in hints else value)
        for key, value in data.items()
    }


def _rows() -> List[Dict[str, Any]]:
    full = {
        "id": "r1",
        "count": 3,
        "ratio": 0.5,
        "flag": True,
        "anything": {"x": 1},
        "at": "2026-12-25T10:00:00+00:00",
        "colour": "red",
        "tags": ["a"],
        "meta": {"k": "v"},
        "child": {"name": "c"},
        "children": [{"name": "d"}],
        "unhinted": object,
    }
    odd = {
        **full,
        "ratio": None,
        "at": None,
        "colour": "RED",
        "tags": "not a list",
        "meta": "not a dict",
        "child": "a plain string",
        "children": None,
    }
    return [full, odd]


def test_the_conversion_matches_converting_every_column() -> None:
    for row in _rows():
        assert _process_nested_objects(row, _Row) == _every_column(row, _Row)


def test_only_columns_returned_as_they_are_skip_the_conversion() -> None:
    kinds = _field_kinds(_Row, _cached_type_hints(_Row))
    assert {k for k, v in kinds.items() if v == "same"} == {
        "id",
        "count",
        "ratio",
        "flag",
        "anything",
    }
    assert kinds["colour"] == "enum"
    assert kinds["tags"] == "list"
    assert kinds["meta"] == "dict"
    assert kinds["at"] == "model"


class _Entity:
    def __init__(self) -> None:
        self.id = "e1"
        self.size = 2
        self.on = False
        self.none = None
        self.at = datetime(2026, 12, 25, tzinfo=timezone.utc)
        self.colour = _Colour.RED
        self.items = [1, "two"]
        self.inner = {"k": 1, "_hidden": 2, "when": datetime(2026, 1, 1)}
        self._private = "skipped"


def test_an_entity_converts_its_plain_and_other_values() -> None:
    assert obj_to_dict(_Entity()) == {
        "id": "e1",
        "size": 2,
        "on": False,
        "none": None,
        "at": "2026-12-25T00:00:00+00:00",
        "colour": "red",
        "items": [1, "two"],
        "inner": {"k": 1, "when": "2026-01-01T00:00:00"},
    }


def test_datetimes_are_given_in_the_requesters_timezone() -> None:
    entity = _Entity()
    try:
        set_request_user({"user_id": "u1", "timezone": "America/Denver"})
        local = obj_to_dict(entity)
        set_request_user({"user_id": "u1", "timezone": "Not/AZone"})
        unknown = obj_to_dict(entity)
    finally:
        clear_request_context()
    assert local["at"] == "2026-12-24T17:00:00-07:00"
    # A naive datetime has no zone to convert from: it is given as stored.
    assert local["inner"]["when"] == "2026-01-01T00:00:00"
    assert unknown["at"] == "2026-12-25T00:00:00+00:00"
