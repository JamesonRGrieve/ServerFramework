# SPDX-License-Identifier: AGPL-3.0-or-later
"""A date filter takes any ISO 8601 value, or refuses it.

Regression: the ``before``/``after``/``eq`` path parsed only
``%Y-%m-%dT%H:%M:%S[.%f]`` and ``%Y-%m-%d``. A browser's ``toISOString()``
(``...Z``) or any ``+hh:mm``/``-hh:mm`` offset fell through as the raw string
and was compared with the column as text, so ``?updated_at__after=...Z``
matched nothing it should, silently. Now every value is parsed with
``datetime.fromisoformat``, an aware one normalised to naive UTC (as the
timestamp columns hold it, ``utc_now``), and anything unparseable is a 422
naming the field. Run against a real SQLite table."""

from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, FrozenSet, Iterator, List, cast

import pytest
from fastapi import HTTPException
from pydantic import BaseModel
from sqlalchemy import Column, DateTime, Integer, create_engine, select
from sqlalchemy.orm import declarative_base

from zephyrex.logic.AbstractLogicManager import AbstractBLLManager
from zephyrex.logic.AbstractLogicManager.manager import parse_datetime_filter
from zephyrex.pydantic2.fastapi.routes import _plain_filter_value

Base: Any = declarative_base()


class Stamped(Base):
    __tablename__ = "stamped"
    id = Column(Integer, primary_key=True)
    updated_at = Column(DateTime)


# Naive UTC, as utc_now() stamps them.
STORED = {
    "ten": datetime(2026, 12, 7, 10, 0, 0, 250000),
    "noon": datetime(2026, 12, 7, 12, 0, 0, 500000),
    "six": datetime(2026, 12, 7, 18, 0, 0),
    "next": datetime(2026, 12, 8, 1, 0, 0),
}


class StampedModel(BaseModel):
    updated_at: datetime


class _Manager:
    """What build_search_filters reads from a manager: one date field."""

    Model = StampedModel

    DB = Stamped
    search_transformers: Dict[str, Any] = {}

    @staticmethod
    def get_field_types() -> Any:
        return [], [], ["updated_at"], []

    @staticmethod
    def _decimal_fields() -> FrozenSet[str]:
        return frozenset()

    @staticmethod
    def _day_fields() -> FrozenSet[str]:
        return frozenset()

    @staticmethod
    def _choice_fields() -> Dict[str, Any]:
        return {}


@pytest.fixture
def engine() -> Iterator[Any]:
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with engine.begin() as connection:
        connection.execute(
            Stamped.__table__.insert(),
            [{"id": i, "updated_at": at} for i, at in enumerate(STORED.values())],
        )
    yield engine
    engine.dispose()


def _found(engine: Any, value: Any) -> List[str]:
    filters = cast(Any, AbstractBLLManager).build_search_filters(
        _Manager(), {"updated_at": value}
    )
    names = {at: name for name, at in STORED.items()}
    with engine.connect() as connection:
        rows = connection.execute(select(Stamped.updated_at).where(*filters))
        return sorted(names[at] for at in rows.scalars())


@pytest.mark.parametrize(
    "given",
    [
        "2026-12-07T11:00:00Z",
        "2026-12-07T11:00:00.000Z",
        "2026-12-07T11:00:00+00:00",
        "2026-12-07T05:00:00-06:00",
        "2026-12-07T16:30:00+05:30",
        "2026-12-07T11:00:00",
        # ``+00:00`` sent unencoded: the query string decodes ``+`` to a space.
        "2026-12-07T11:00:00 00:00",
    ],
)
def test_after_takes_a_zone_or_an_offset(engine, given) -> None:
    assert _found(engine, {"after": given}) == ["next", "noon", "six"]


def test_before_with_a_negative_offset_is_the_utc_instant(engine) -> None:
    # 06:30 at -06:00 is 12:30 UTC.
    assert _found(engine, {"before": "2026-12-07T06:30:00-06:00"}) == ["noon", "ten"]


def test_a_bare_day_bound_starts_at_midnight(engine) -> None:
    assert _found(engine, {"after": "2026-12-08"}) == ["next"]
    assert _found(engine, {"before": "2026-12-08"}) == ["noon", "six", "ten"]


def test_on_is_the_utc_day_of_the_instant(engine) -> None:
    # 20:00 at -06:00 on the 7th is 02:00 UTC on the 8th.
    assert _found(engine, {"on": "2026-12-07T20:00:00-06:00"}) == ["next"]
    assert _found(engine, {"eq": "2026-12-07T10:00:00Z"}) == ["noon", "six", "ten"]


def test_a_direct_value_is_its_second_in_utc(engine) -> None:
    assert _found(engine, "2026-12-07T06:00:00-06:00") == ["noon"]
    assert _found(engine, "2026-12-07T12:00:00Z") == ["noon"]


@pytest.mark.parametrize("op", ["after", "before", "eq", "on"])
@pytest.mark.parametrize("given", ["yesterday", "2026-13-01T00:00:00Z", "", "12"])
def test_an_unparseable_value_is_a_422_naming_the_field(engine, op, given) -> None:
    with pytest.raises(HTTPException) as refused:
        _found(engine, {op: given})
    assert refused.value.status_code == 422
    assert cast(Dict[str, Any], refused.value.detail)["invalid_fields"] == [
        "updated_at"
    ]


def test_an_unparseable_direct_value_is_a_422(engine) -> None:
    with pytest.raises(HTTPException) as refused:
        _found(engine, "not-a-time")
    assert refused.value.status_code == 422


def test_the_parser_normalises_to_naive_utc() -> None:
    assert parse_datetime_filter("at", "2026-12-07T05:00:00-06:00") == datetime(
        2026, 12, 7, 11, 0
    )
    assert parse_datetime_filter("at", "2026-12-07") == date(2026, 12, 7)
    aware = datetime(2026, 12, 7, 5, tzinfo=timezone(timedelta(hours=-6)))
    assert parse_datetime_filter("at", aware) == datetime(2026, 12, 7, 11, 0)


def test_a_plain_aware_datetime_query_value_goes_as_naive_utc() -> None:
    aware = datetime(2026, 12, 7, 5, 0, 0, 500000, tzinfo=timezone(-timedelta(hours=6)))
    assert _plain_filter_value(aware) == datetime(2026, 12, 7, 11, 0, 0, 500000)
    naive = datetime(2026, 12, 7, 11)
    assert _plain_filter_value(naive) == naive
