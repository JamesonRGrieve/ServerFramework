# SPDX-License-Identifier: AGPL-3.0-or-later
"""The list route's fast paths give what the slow ones gave: the encoded
response writes the bytes ``JSONResponse(jsonable_encoder(...))`` wrote,
and the field ACL applied to a whole list matches it applied row by row."""

import enum
import uuid
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from zephyrex.lib.FieldACL import FieldACLCache, requires
from zephyrex.pydantic2.fastapi.resource import (
    EncodedJSONResponse,
    apply_field_acl_to_payload,
)


class _Plain(enum.Enum):
    A = "a"


class _Text(str, enum.Enum):
    B = "b"


class _Number(enum.IntEnum):
    C = 3


class _Inner(BaseModel):
    at: datetime
    tags: List[str]


def _old(content: Any) -> bytes:
    return bytes(JSONResponse(content=jsonable_encoder(content)).body)


def _new(content: Any) -> bytes:
    return bytes(EncodedJSONResponse(content=content).body)


def _row(i: int) -> Dict[str, Any]:
    return {
        "id": str(uuid.UUID(int=i)),
        "uuid": uuid.UUID(int=i + 1),
        "aware": datetime(2026, 12, 25, 10, i % 60, tzinfo=timezone.utc),
        "naive": datetime(2026, 12, 25, 10, 0, 0, 123456),
        "day": date(2026, 12, 25),
        "clock": time(10, 30),
        "span": timedelta(minutes=90),
        "whole": Decimal("12"),
        "fraction": Decimal("12.50"),
        "plain": _Plain.A,
        "text": _Text.B,
        "number": _Number.C,
        "set": {"x"},
        "frozen": frozenset({1}),
        "raw": b"bytes",
        "pair": (1, "two"),
        "model": _Inner(at=datetime(2026, 1, 1, tzinfo=timezone.utc), tags=["t"]),
        "nested": {"list": [None, True, 1.5, "é ✓"], 7: "int key"},
        "none": None,
    }


def test_the_encoded_response_writes_the_bytes_jsonable_encoder_did() -> None:
    content = {"messages": [_row(i) for i in range(3)], "pagination": {"total": 3}}
    assert _new(content) == _old(content)


def test_a_key_json_refuses_falls_back_to_the_encoder() -> None:
    content = {"by_id": {uuid.UUID(int=5): "five"}, "at": date(2026, 12, 25)}
    assert _new(content) == _old(content)


def test_a_value_out_of_json_range_is_still_refused() -> None:
    with pytest.raises(ValueError):
        _new({"x": float("nan")})


class _Secret(BaseModel):
    id: str
    name: str
    salary: int = Field(0, json_schema_extra=requires("hr.salary.read"))


@pytest.mark.parametrize("granted", [False, True])
def test_the_field_acl_on_a_whole_list_matches_it_row_by_row(granted: bool) -> None:
    requester = SimpleNamespace(id="u1", has_permission=lambda _name: granted)
    manager = SimpleNamespace(requester=requester, model_registry=None)
    rows = [{"id": str(i), "name": f"n{i}", "salary": i} for i in range(5)]
    cache = FieldACLCache()
    one_by_one = [
        apply_field_acl_to_payload(row, manager, _Secret, cache=cache) for row in rows
    ]
    whole = apply_field_acl_to_payload(rows, manager, _Secret, cache=FieldACLCache())
    assert whole == one_by_one
    assert all(("salary" in row) is granted for row in whole)
