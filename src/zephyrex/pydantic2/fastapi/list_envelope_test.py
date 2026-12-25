# SPDX-License-Identifier: AGPL-3.0-or-later
"""The list envelope built straight from the manager's rows gives what the
old path gave: the rows dumped, validated into the envelope and dumped
again. Envelopes it cannot take that way still go the old way."""

import enum
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import pytest
from pydantic import BaseModel, Field, computed_field, field_validator

from zephyrex.pydantic2.fastapi.resource import serialize_for_response
from zephyrex.pydantic2.fastapi.routes import _list_envelope, _plain_envelope_item


class _Kind(str, enum.Enum):
    NOTE = "note"


class _Inner(BaseModel):
    at: datetime
    tags: List[str] = []


class _Row(BaseModel):
    id: str
    kind: _Kind = _Kind.NOTE
    body: Optional[str] = None
    secret: str = Field("", exclude=True)
    inner: Optional[_Inner] = None
    meta: Dict[str, Any] = {}

    @computed_field  # type: ignore[prop-decorator]
    @property
    def size(self) -> int:
        return len(self.body or "")


class _Envelope(BaseModel):
    rows: List[_Row]


class _Validated(BaseModel):
    rows: List[_Row]

    @field_validator("rows")
    @classmethod
    def _keep(cls, value: List[_Row]) -> List[_Row]:
        return value


class _TwoFields(BaseModel):
    rows: List[_Row]
    note: str = "x"


class _Dicts(BaseModel):
    rows: List[Dict[str, Any]]


class _SubRow(_Row):
    extra: int = 1


def _rows() -> List[_Row]:
    return [
        _Row(
            id="1",
            body="hello",
            secret="s",
            inner=_Inner(at=datetime(2026, 12, 25, tzinfo=timezone.utc), tags=["a"]),
            meta={"n": 1, "nested": {"k": [1, 2]}},
        ),
        _Row(id="2"),
    ]


def _old(envelope: Any, rows: Any) -> Dict[str, Any]:
    instance = envelope(rows=serialize_for_response(rows))
    dumped: Dict[str, Any] = instance.model_dump()
    return dumped


def test_rows_go_into_a_plain_envelope_as_they_are() -> None:
    rows = _rows()
    instance, dumped = _list_envelope(_Envelope, "rows", rows)
    assert dumped is not None
    assert instance.rows[0] is rows[0]
    assert {"rows": dumped} == instance.model_dump() == _old(_Envelope, rows)
    assert "secret" not in dumped[0] and dumped[0]["size"] == 5


def test_an_empty_list_takes_the_plain_path() -> None:
    instance, dumped = _list_envelope(_Envelope, "rows", [])
    assert dumped == [] and instance.rows == []


@pytest.mark.parametrize(
    "envelope", [_Validated, _TwoFields, _Dicts], ids=["validator", "two", "dicts"]
)
def test_other_envelopes_go_the_old_way(envelope: Any) -> None:
    assert _plain_envelope_item(envelope, "rows") is None
    rows = _rows()
    instance, dumped = _list_envelope(envelope, "rows", rows)
    assert dumped is None
    assert instance.model_dump() == _old(envelope, rows)


def test_rows_of_another_class_go_the_old_way() -> None:
    rows: List[Any] = [_SubRow(id="1"), _Row(id="2")]
    instance, dumped = _list_envelope(_Envelope, "rows", rows)
    assert dumped is None
    assert type(instance.rows[0]) is _Row
    assert instance.model_dump() == _old(_Envelope, rows)


def test_the_item_model_is_found_only_for_a_list_field_named_by_the_key() -> None:
    assert _plain_envelope_item(_Envelope, "rows") is _Row
    assert _plain_envelope_item(_Envelope, "other") is None
