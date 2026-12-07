# SPDX-License-Identifier: AGPL-3.0-or-later
"""A Decimal filter compares numbers, not the text its column holds.

A Decimal field is a String column (TYPE_MAPPING has no Decimal), so a text
comparison misses ``1.50`` against a stored ``1.5``, and before this a
Decimal field was in no type category, so ``?<field>__eq=`` on one was
dropped silently. Now both sides are cast to NUMERIC: run here against a
real SQLite table holding the values as text, as the generated tables do."""

from decimal import Decimal
from typing import Any, Dict, Iterator, List

import pytest
from fastapi import HTTPException
from sqlalchemy import Column, Integer, MetaData, String, Table, create_engine, select

from zephyrex.logic.AbstractLogicManager.manager import decimal_conditions
from zephyrex.pydantic2.fastapi.routes import _plain_filter_value

STORED = ["1.5", "1.51", "2", "10"]


@pytest.fixture
def table() -> Iterator[Any]:
    engine = create_engine("sqlite://")
    metadata = MetaData()
    rows = Table(
        "amounts",
        metadata,
        Column("id", Integer, primary_key=True),
        Column("amount", String),
    )
    metadata.create_all(engine)
    with engine.begin() as connection:
        connection.execute(rows.insert(), [{"amount": v} for v in STORED])
    yield engine, rows
    engine.dispose()


def _found(table: Any, criterion: Dict[str, Any]) -> List[str]:
    engine, rows = table
    query = select(rows.c.amount).where(*decimal_conditions(rows.c.amount, criterion))
    with engine.connect() as connection:
        return sorted(connection.execute(query).scalars())


@pytest.mark.parametrize("given", ["1.5", "1.50", "1.500", " 1.5 "])
def test_equal_numbers_are_found_however_written(table, given) -> None:
    assert _found(table, {"eq": given}) == ["1.5"]


def test_a_near_number_is_not_found(table) -> None:
    assert _found(table, {"eq": "1.51"}) == ["1.51"]
    assert _found(table, {"eq": "1.49"}) == []


def test_order_is_numeric_not_textual(table) -> None:
    """As text, "10" < "2"; as numbers it is the largest."""
    assert _found(table, {"gt": "1.5"}) == ["1.51", "10", "2"]
    assert _found(table, {"gteq": "2", "lt": "10.0"}) == ["2"]
    assert _found(table, {"neq": "1.50"}) == ["1.51", "10", "2"]


@pytest.mark.parametrize("given", ["abc", "NaN", "Infinity", ""])
def test_a_value_that_is_not_a_number_is_a_422(given) -> None:
    rows = Table("t", MetaData(), Column("amount", String))
    with pytest.raises(HTTPException) as refused:
        decimal_conditions(rows.c.amount, {"eq": given})
    assert refused.value.status_code == 422


def test_a_plain_decimal_query_value_goes_as_a_numeric_criterion() -> None:
    assert _plain_filter_value(Decimal("1.50")) == {"eq": "1.50"}


@pytest.mark.parametrize(
    "dialect,rendered",
    [
        ("mysql", "DECIMAL(38, 10)"),
        ("postgresql", "NUMERIC(38, 10)"),
        ("sqlite", "NUMERIC(38, 10)"),
    ],
)
def test_each_dialect_casts_with_a_scale_wide_enough_for_money(
    dialect: str, rendered: str
) -> None:
    """Compile only (no MySQL lane). MySQL's CAST takes DECIMAL, not NUMERIC,
    and a bare DECIMAL is (10, 0), which would round 1.5 to 2."""
    from sqlalchemy.dialects import mysql, postgresql, sqlite

    dialects = {
        "mysql": mysql.dialect(),
        "postgresql": postgresql.dialect(),
        "sqlite": sqlite.dialect(),
    }
    rows = Table("amounts", MetaData(), Column("amount", String))
    query = select(rows.c.amount).where(
        *decimal_conditions(rows.c.amount, {"eq": "1.50"})
    )
    sql = str(query.compile(dialect=dialects[dialect]))
    assert sql.count(f"AS {rendered})") == 2, sql
    assert "AS NUMERIC)" not in sql and "AS DECIMAL)" not in sql, sql
