# SPDX-License-Identifier: AGPL-3.0-or-later
"""Which database errors are a conflict (409), and what of them is said.

SQLite errors are real ones, raised by a real table through SQLAlchemy as a
route sees them. PostgreSQL's and MySQL's are stand-ins shaped as their
drivers raise them (psycopg's ``sqlstate``/``diag``, psycopg2's ``pgcode``,
PyMySQL's ``args``): no server of either runs here."""

from typing import Any, Iterator, Optional

import pytest
from sqlalchemy import (
    Column,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    String,
    Table,
    UniqueConstraint,
    create_engine,
    event,
    text,
)
from sqlalchemy.exc import IntegrityError as SAIntegrityError

from zephyrex.lib.DbConflict import conflict_of
from zephyrex.pydantic2.fastapi.resource import conflict_response

metadata = MetaData()
parents = Table("parents", metadata, Column("id", Integer, primary_key=True))
things = Table(
    "things",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("email", String, unique=True),
    Column("team", String),
    Column("slot", String),
    Column("label", String, nullable=False, default="x"),
    Column("parent_id", Integer, ForeignKey("parents.id")),
    Column("deleted_at", String),
    UniqueConstraint("team", "slot", name="uq_team_slot"),
)
# A unique "live" index, as provider_extensions has: one live row per key.
Index(
    "uq_things_live_label",
    things.c.label,
    unique=True,
    sqlite_where=text("deleted_at IS NULL"),
)


@pytest.fixture
def engine() -> Iterator[Any]:
    engine = create_engine("sqlite://")

    @event.listens_for(engine, "connect")
    def _foreign_keys(connection: Any, _record: Any) -> None:
        connection.execute("PRAGMA foreign_keys=ON")

    metadata.create_all(engine)
    with engine.begin() as connection:
        connection.execute(parents.insert(), [{"id": 1}])
        connection.execute(
            things.insert(),
            [{"id": 1, "email": "a@x", "team": "t", "slot": "s", "label": "one"}],
        )
    yield engine
    engine.dispose()


def _raised(engine: Any, row: dict) -> SAIntegrityError:
    with pytest.raises(SAIntegrityError) as raised:
        with engine.begin() as connection:
            connection.execute(things.insert(), [row])
    return raised.value


# -- SQLite, for real ----------------------------------------------------------


@pytest.mark.parametrize(
    "row,fields",
    [
        ({"id": 2, "email": "a@x", "label": "two"}, ["email"]),
        ({"id": 2, "team": "t", "slot": "s", "label": "two"}, ["team", "slot"]),
        ({"id": 1, "label": "two"}, ["id"]),
        ({"id": 2, "label": "one"}, ["label"]),
    ],
    ids=["unique-column", "composite", "primary-key", "live-index"],
)
def test_a_sqlite_unique_violation_is_a_conflict_naming_its_columns(
    engine, row, fields
) -> None:
    conflict = conflict_of(_raised(engine, row))
    assert conflict is not None
    assert conflict.fields == fields


@pytest.mark.parametrize(
    "row",
    [
        {"id": 2, "label": "two", "parent_id": 99},
        {"id": 2, "label": None},
    ],
    ids=["foreign-key", "not-null"],
)
def test_a_sqlite_foreign_key_or_not_null_violation_is_not_a_conflict(
    engine, row
) -> None:
    assert conflict_of(_raised(engine, row)) is None


def test_the_409_says_which_columns_and_nothing_of_the_sql(engine) -> None:
    err = _raised(engine, {"id": 2, "email": "a@x", "label": "two"})
    response = conflict_response(err)
    assert response is not None and response.status_code == 409
    assert response.detail == {
        "message": "Conflicts with an existing record",
        "code": "conflict",
        "fields": ["email"],
    }
    said = str(response.detail)
    for leaked in ("INSERT", "things", "a@x", "UNIQUE", "constraint"):
        assert leaked not in said


def test_other_errors_are_not_conflicts() -> None:
    assert conflict_of(ValueError("UNIQUE constraint failed: t.a")) is None
    assert conflict_of(RuntimeError("boom")) is None


# -- PostgreSQL and MySQL, as their drivers raise them --------------------------


def _driver_error(module: str, *args: Any, **attrs: Any) -> BaseException:
    cls = type("IntegrityError", (Exception,), {"__module__": module})
    err = cls(*args)
    for name, value in attrs.items():
        setattr(err, name, value)
    return err


class _Diag:
    def __init__(self, detail: Optional[str]) -> None:
        self.message_detail = detail


def _wrapped(orig: BaseException) -> SAIntegrityError:
    return SAIntegrityError("INSERT INTO things ...", {}, orig)


def test_postgres_unique_violation_names_its_columns_not_its_values() -> None:
    orig = _driver_error(
        "psycopg.errors",
        'duplicate key value violates unique constraint "uq_team_slot"',
        sqlstate="23505",
        diag=_Diag("Key (team, slot)=(t, s) already exists."),
    )
    conflict = conflict_of(_wrapped(orig))
    assert conflict is not None and conflict.fields == ["team", "slot"]


def test_psycopg2_pgcode_is_read_too() -> None:
    orig = _driver_error(
        "psycopg2.errors",
        "duplicate key value",
        pgcode="23505",
        diag=_Diag('Key ("email")=(a@x) already exists.'),
    )
    conflict = conflict_of(_wrapped(orig))
    assert conflict is not None and conflict.fields == ["email"]


@pytest.mark.parametrize("sqlstate", ["23503", "23502"])
def test_postgres_foreign_key_and_not_null_are_not_conflicts(sqlstate) -> None:
    orig = _driver_error("psycopg.errors", "violates", sqlstate=sqlstate)
    assert conflict_of(_wrapped(orig)) is None


def test_mysql_duplicate_entry_is_a_conflict_without_fields() -> None:
    orig = _driver_error(
        "pymysql.err", 1062, "Duplicate entry 'a@x' for key 'things.email'"
    )
    conflict = conflict_of(_wrapped(orig))
    assert conflict is not None and conflict.fields == []
    response = conflict_response(_wrapped(orig))
    assert response is not None and "fields" not in response.detail


@pytest.mark.parametrize("code", [1452, 1048])
def test_mysql_foreign_key_and_not_null_are_not_conflicts(code) -> None:
    orig = _driver_error("pymysql.err", code, "Cannot add or update a child row")
    assert conflict_of(_wrapped(orig)) is None
