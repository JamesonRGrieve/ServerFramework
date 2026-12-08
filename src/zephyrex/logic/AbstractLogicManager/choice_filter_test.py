# SPDX-License-Identifier: AGPL-3.0-or-later
"""A criterion on a Literal or enum field filters; one the manager cannot
apply is a 422, never a silent skip.

Regression (SF Domain, sf-domain-17): ``?period__eq=`` on CostSummary did
nothing. ``get_field_types`` put only str, int/float, bool and date fields in
a category, and ``build_search_filters`` skipped any criterion on a field in
none, in the query form and in a search body alike, so a client asking for
some rows got all of them.

Now a Literal or enum of text is a string field and one of numbers a numeric
field, each value checked against the allowed set (a 422 listing them). Any
operator a field cannot be filtered by, and any criterion on a field in no
category (a list, a dict), is a 422 naming the field. Run against a real
SQLite table, through the manager's own categorisation."""

from enum import Enum
from typing import Any, Dict, Iterator, List, Literal, Optional, cast

import pytest
from fastapi import HTTPException
from pydantic import BaseModel
from sqlalchemy import JSON, Column, Integer, String, create_engine, select
from sqlalchemy.orm import declarative_base

from zephyrex.logic.AbstractLogicManager import AbstractBLLManager


class Priority(int, Enum):
    LOW = 1
    HIGH = 2


class Colour(str, Enum):
    RED = "red"
    BLUE = "blue"


class TicketModel(BaseModel):
    title: str
    status: Literal["open", "closed", "held"]
    priority: Optional[Priority] = None
    colour: Optional[Colour] = None
    tags: Optional[List[str]] = None
    meta: Optional[Dict[str, Any]] = None


Base: Any = declarative_base()


class Ticket(Base):
    __tablename__ = "tickets"
    id = Column(Integer, primary_key=True)
    title = Column(String)
    status = Column(String)
    priority = Column(Integer)
    colour = Column(String)
    tags = Column(JSON)
    meta = Column(JSON)


ROWS = [
    {"id": 1, "title": "a", "status": "open", "priority": 1, "colour": "red"},
    {"id": 2, "title": "b", "status": "closed", "priority": 2, "colour": "blue"},
    {"id": 3, "title": "c", "status": "held", "priority": 2, "colour": "red"},
]


class _Registry:
    @staticmethod
    def apply(model: Any) -> Any:
        return model


_REAL = cast(Any, AbstractBLLManager)


class _Manager:
    """The manager's own categorisation, over TicketModel and its table."""

    Model = TicketModel
    DB = Ticket
    model_registry = _Registry()
    search_transformers: Dict[str, Any] = {}
    get_field_types = _REAL.get_field_types
    _decimal_fields = _REAL._decimal_fields
    _day_fields = _REAL._day_fields
    _choice_fields = _REAL._choice_fields
    build_search_filters = _REAL.build_search_filters


@pytest.fixture
def engine() -> Iterator[Any]:
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with engine.begin() as connection:
        connection.execute(Ticket.__table__.insert(), ROWS)
    yield engine
    engine.dispose()


def _found(engine: Any, criteria: Dict[str, Any]) -> List[int]:
    filters = _Manager().build_search_filters(criteria)
    with engine.connect() as connection:
        return sorted(connection.execute(select(Ticket.id).where(*filters)).scalars())


def _refused(engine: Any, criteria: Dict[str, Any]) -> Dict[str, Any]:
    with pytest.raises(HTTPException) as refused:
        _found(engine, criteria)
    assert refused.value.status_code == 422
    detail = cast(Dict[str, Any], refused.value.detail)
    return detail


# -- A Literal of text ---------------------------------------------------------


@pytest.mark.parametrize(
    "criterion,expected",
    [
        ({"eq": "open"}, [1]),
        ({"neq": "open"}, [2, 3]),
        # As the query string carries it, and as a search body does.
        ({"in": "open, held"}, [1, 3]),
        ({"in": ["open", "held"]}, [1, 3]),
        ({"eq": None}, [1, 2, 3]),
    ],
)
def test_a_literal_field_filters(engine, criterion, expected) -> None:
    assert _found(engine, {"status": criterion}) == expected


@pytest.mark.parametrize(
    "criterion", [{"eq": "nope"}, {"neq": "nope"}, {"in": "open,nope"}]
)
def test_a_value_outside_the_literal_is_a_422_listing_it(engine, criterion) -> None:
    detail = _refused(engine, {"status": criterion})
    assert detail["invalid_fields"] == ["status"]
    assert detail["allowed_values"] == ["open", "closed", "held"]


# -- Enums ---------------------------------------------------------------------


def test_an_int_enum_filters_as_a_number(engine) -> None:
    assert _found(engine, {"priority": {"eq": "2"}}) == [2, 3]
    assert _found(engine, {"priority": {"eq": Priority.LOW}}) == [1]
    assert _found(engine, {"priority": {"in": "1,2"}}) == [1, 2, 3]
    assert _refused(engine, {"priority": {"eq": "3"}})["allowed_values"] == [1, 2]


def test_a_str_enum_filters_as_text(engine) -> None:
    assert _found(engine, {"colour": {"eq": "red"}}) == [1, 3]
    assert _found(engine, {"colour": {"neq": Colour.RED}}) == [2]
    assert _refused(engine, {"colour": {"eq": "green"}})["allowed_values"] == [
        "red",
        "blue",
    ]


# -- What cannot be filtered is refused ----------------------------------------


@pytest.mark.parametrize(
    "field,criterion",
    [
        ("tags", {"eq": "x"}),
        ("tags", {"in": "x"}),
        ("meta", {"eq": "x"}),
        # A dict field's own value, sent as if it were a criterion.
        ("meta", {"a": 1}),
    ],
)
def test_a_field_in_no_category_is_a_422_naming_it(engine, field, criterion) -> None:
    detail = _refused(engine, {field: criterion})
    assert detail["invalid_fields"] == [field]
    assert detail["valid_operators"] == []


@pytest.mark.parametrize(
    "field,criterion",
    [
        ("title", {"lt": "m"}),
        ("status", {"gt": "a"}),
        # A Literal is matched whole: a text operator on it is refused.
        ("status", {"sw": "cl"}),
        ("colour", {"inc": "re"}),
        ("priority", {"sw": "1"}),
        ("title", {"eq": "a", "before": "2026-01-01"}),
    ],
)
def test_an_operator_the_field_cannot_take_is_a_422(engine, field, criterion) -> None:
    assert _refused(engine, {field: criterion})["invalid_fields"] == [field]


def test_a_plain_text_field_takes_neq(engine) -> None:
    assert _found(engine, {"title": {"neq": "a"}}) == [2, 3]
