# SPDX-License-Identifier: AGPL-3.0-or-later
"""The column type each scalar field type gets.

A ``date`` was a String column while its migrations made a DATE, and
PostgreSQL refused every write of one (DatatypeMismatch): it is a Date
now. A type with no mapping is refused, naming the model, field and type.
"""

from datetime import date, datetime
from decimal import Decimal
from enum import Enum, IntEnum
from typing import Any, Literal, Optional

import pytest
from sqlalchemy import Date, DateTime, Integer, String

from zephyrex.pydantic2.sqlalchemy import builder
from zephyrex.pydantic2.sqlalchemy.builder import _create_column_from_field


class Colour(str, Enum):
    RED = "red"


class Level(IntEnum):
    LOW = 0


@pytest.mark.parametrize("field_type", [date, Optional[date]])
def test_a_date_is_a_date_column(field_type: Any) -> None:
    column = _create_column_from_field("on", field_type, owner="Probe")
    assert column is not None
    assert isinstance(column.type, Date) and not isinstance(column.type, DateTime)


@pytest.mark.parametrize("field_type", [Level, Optional[Level]])
def test_an_int_enum_is_an_integer_column(field_type: Any) -> None:
    """An IntEnum's value is an int, and its migration makes an INTEGER
    (ai_agents' activities.state): the model's column now agrees."""
    column = _create_column_from_field("level", field_type, owner="Probe")
    assert column is not None and isinstance(column.type, Integer)


def test_a_datetime_stays_a_datetime_column() -> None:
    column = _create_column_from_field("at", datetime, owner="Probe")
    assert column is not None and isinstance(column.type, DateTime)


@pytest.mark.parametrize(
    "field_type",
    [Colour, Literal["a", "b"], Decimal],
    ids=["enum", "literal", "decimal"],
)
def test_text_by_design_is_string_and_not_a_fall_through(
    field_type: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(builder, "FELL_THROUGH", [])
    column = _create_column_from_field("value", field_type, owner="Probe")
    assert column is not None and isinstance(column.type, String)
    assert builder.FELL_THROUGH == []


def test_an_unmapped_type_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    class Opaque:
        pass

    monkeypatch.setattr(builder, "FELL_THROUGH", [])
    with pytest.raises(TypeError, match=r"Probe\.blob: no column type for .*Opaque"):
        _create_column_from_field("blob", Opaque, owner="Probe")
    assert [(o, n) for o, n, _ in builder.FELL_THROUGH] == [("Probe", "blob")]
