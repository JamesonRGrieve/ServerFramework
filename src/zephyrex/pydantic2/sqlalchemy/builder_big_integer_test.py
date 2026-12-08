# SPDX-License-Identifier: AGPL-3.0-or-later
"""An int field opts into 64-bit storage with
``json_schema_extra={"big_integer": True}``: BIGINT on SQLite, Postgres and
MySQL alike. Without the marker (or with it on a non-int) nothing changes."""

from typing import Any, Optional

import pytest
from pydantic import BaseModel, Field
from pydantic.json_schema import JsonDict
from sqlalchemy import Column, MetaData, Table
from sqlalchemy.dialects import mysql, postgresql, sqlite
from sqlalchemy.schema import CreateTable

from zephyrex.pydantic2.sqlalchemy.builder import (
    _create_column_from_field,
    is_big_integer,
)

BIG: JsonDict = {"big_integer": True}


class Sample(BaseModel):
    plain: int = 0
    big: int = Field(0, json_schema_extra=BIG)
    big_optional: Optional[int] = Field(None, json_schema_extra=BIG)
    big_union: int | None = Field(None, json_schema_extra=BIG)
    said_no: int = Field(0, json_schema_extra={"big_integer": False})
    truthy_not_true: int = Field(0, json_schema_extra={"big_integer": "yes"})
    text: str = Field("", json_schema_extra=BIG)


def _column(name: str) -> Column:
    field = Sample.model_fields[name]
    column = _create_column_from_field(name, Sample.__annotations__[name], field)
    assert column is not None
    # The builder leaves naming to the declarative class it builds; a bare
    # Table needs the name set.
    column.name = name
    return column


def _ddl(name: str, dialect: Any) -> str:
    table = Table(f"t_{name}", MetaData(), _column(name))
    return str(CreateTable(table).compile(dialect=dialect)).upper()


DIALECTS = [sqlite.dialect(), postgresql.dialect(), mysql.dialect()]


@pytest.mark.parametrize("dialect", DIALECTS, ids=lambda d: d.name)
@pytest.mark.parametrize("name", ["big", "big_optional", "big_union"])
def test_a_marked_int_is_bigint_on_every_dialect(name: str, dialect: Any) -> None:
    assert "BIGINT" in _ddl(name, dialect)


@pytest.mark.parametrize("dialect", DIALECTS, ids=lambda d: d.name)
@pytest.mark.parametrize("name", ["plain", "said_no", "truthy_not_true"])
def test_an_unmarked_int_stays_integer(name: str, dialect: Any) -> None:
    ddl = _ddl(name, dialect)
    assert "BIGINT" not in ddl and "INTEGER" in ddl


def test_the_marker_changes_only_ints() -> None:
    assert "BIGINT" not in _ddl("text", sqlite.dialect())
    assert "VARCHAR" in _ddl("text", postgresql.dialect())


def test_nullability_follows_the_annotation() -> None:
    assert _column("big").nullable is False
    assert _column("big_optional").nullable is True
    assert _column("big_union").nullable is True


@pytest.mark.parametrize(
    "extra, expected",
    [(BIG, True), ({"big_integer": False}, False), ({}, False), (None, False)],
)
def test_is_big_integer_reads_only_a_true_marker(extra: Any, expected: bool) -> None:
    field = Field(0, json_schema_extra=extra) if extra is not None else Field(0)
    assert is_big_integer(field) is expected
