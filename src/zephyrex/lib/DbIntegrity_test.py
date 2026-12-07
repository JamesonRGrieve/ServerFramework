# SPDX-License-Identifier: AGPL-3.0-or-later
"""Which database integrity errors are the caller's, and what of them is said.

SQLite errors are real ones, raised by a real table through SQLAlchemy as a
route sees them. PostgreSQL's and MySQL's are stand-ins shaped as their
drivers raise them (psycopg's ``sqlstate``/``diag``, psycopg2's ``pgcode``,
PyMySQL's ``args``): no server of either runs here."""

from typing import Any, Iterator, Optional

import pytest
from sqlalchemy import (
    CheckConstraint,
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

from zephyrex.lib.DbIntegrity import violation_of
from zephyrex.pydantic2.fastapi.resource import integrity_response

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
    Column("size", Integer, CheckConstraint("size >= 0")),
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
            [
                {
                    "id": 1,
                    "email": "a@x",
                    "team": "t",
                    "slot": "s",
                    "label": "one",
                    "parent_id": 1,
                }
            ],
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
    "row,kind,fields",
    [
        ({"id": 2, "email": "a@x", "label": "two"}, "conflict", ["email"]),
        (
            {"id": 2, "team": "t", "slot": "s", "label": "two"},
            "conflict",
            ["team", "slot"],
        ),
        ({"id": 1, "label": "two"}, "conflict", ["id"]),
        ({"id": 2, "label": "one"}, "conflict", ["label"]),
        ({"id": 2, "label": "two", "parent_id": 99}, "invalid_reference", []),
        ({"id": 2, "label": None}, "missing_field", ["label"]),
    ],
    ids=[
        "unique-column",
        "composite",
        "primary-key",
        "live-index",
        "foreign-key",
        "not-null",
    ],
)
def test_a_sqlite_violation_is_classified_with_its_columns(
    engine, row, kind, fields
) -> None:
    violation = violation_of(_raised(engine, row))
    assert violation is not None
    assert (violation.kind, violation.fields) == (kind, fields)


def test_a_sqlite_check_constraint_is_not_classified(engine) -> None:
    err = _raised(engine, {"id": 2, "label": "two", "size": -1})
    assert violation_of(err) is None
    assert integrity_response(err) is None


@pytest.mark.parametrize(
    "row,status,code,fields",
    [
        ({"id": 2, "email": "a@x", "label": "two"}, 409, "conflict", ["email"]),
        ({"id": 2, "label": "two", "parent_id": 99}, 422, "invalid_reference", None),
        ({"id": 2, "label": None}, 422, "missing_field", ["label"]),
    ],
    ids=["conflict", "foreign-key", "not-null"],
)
def test_the_answer_says_which_columns_and_nothing_of_the_sql(
    engine, row, status, code, fields
) -> None:
    response = integrity_response(_raised(engine, row))
    assert response is not None and response.status_code == status
    detail: Any = response.detail
    assert detail["code"] == code
    assert detail.get("fields") == fields
    said = str({k: v for k, v in detail.items() if k != "fields"})
    for leaked in ("INSERT", "things", "a@x", "99", "constraint", "parents"):
        assert leaked not in said


def test_other_errors_are_not_classified() -> None:
    assert violation_of(ValueError("UNIQUE constraint failed: t.a")) is None
    assert violation_of(RuntimeError("boom")) is None


def test_deleting_a_referenced_row_on_sqlite_reads_as_a_bad_reference(
    engine,
) -> None:
    """SQLite says only ``FOREIGN KEY constraint failed`` either way: it
    cannot tell a missing parent from a parent still referred to."""
    with pytest.raises(SAIntegrityError) as raised:
        with engine.begin() as connection:
            connection.execute(parents.delete())
    violation = violation_of(raised.value)
    assert violation is not None and violation.kind == "invalid_reference"


# -- PostgreSQL and MySQL, as their drivers raise them --------------------------


def _driver_error(module: str, *args: Any, **attrs: Any) -> BaseException:
    cls = type("IntegrityError", (Exception,), {"__module__": module})
    err: BaseException = cls(*args)
    for name, value in attrs.items():
        setattr(err, name, value)
    return err


class _Diag:
    def __init__(
        self, detail: Optional[str] = None, column: Optional[str] = None
    ) -> None:
        self.message_detail = detail
        self.column_name = column


def _wrapped(orig: BaseException) -> SAIntegrityError:
    return SAIntegrityError("INSERT INTO things ...", {}, orig)


@pytest.mark.parametrize(
    "module,code_attr,sqlstate,diag,message,kind,fields",
    [
        (
            "psycopg.errors",
            "sqlstate",
            "23505",
            _Diag("Key (team, slot)=(t, s) already exists."),
            "duplicate key value violates unique constraint",
            "conflict",
            ["team", "slot"],
        ),
        (
            "psycopg2.errors",
            "pgcode",
            "23505",
            _Diag('Key ("email")=(a@x) already exists.'),
            "duplicate key value",
            "conflict",
            ["email"],
        ),
        (
            "psycopg.errors",
            "sqlstate",
            "23503",
            _Diag('Key (parent_id)=(99) is not present in table "parents".'),
            "insert or update violates foreign key constraint",
            "invalid_reference",
            ["parent_id"],
        ),
        (
            "psycopg.errors",
            "sqlstate",
            "23503",
            _Diag('Key (id)=(1) is still referenced from table "things".'),
            "update or delete violates foreign key constraint",
            "still_referenced",
            ["id"],
        ),
        (
            "psycopg.errors",
            "sqlstate",
            "23502",
            _Diag(column="label"),
            'null value in column "label" violates not-null constraint',
            "missing_field",
            ["label"],
        ),
        (
            "psycopg2.errors",
            "pgcode",
            "23502",
            _Diag(),
            'null value in column "label" of relation "things" violates not-null',
            "missing_field",
            ["label"],
        ),
    ],
    ids=[
        "unique",
        "unique-psycopg2",
        "foreign-key",
        "still-referenced",
        "not-null",
        "not-null-from-message",
    ],
)
def test_postgres_violations_name_columns_not_values(
    module, code_attr, sqlstate, diag, message, kind, fields
) -> None:
    orig = _driver_error(module, message, **{code_attr: sqlstate, "diag": diag})
    violation = violation_of(_wrapped(orig))
    assert violation is not None
    assert (violation.kind, violation.fields) == (kind, fields)


def test_a_postgres_check_violation_is_not_classified() -> None:
    orig = _driver_error("psycopg.errors", "violates check", sqlstate="23514")
    assert violation_of(_wrapped(orig)) is None


@pytest.mark.parametrize(
    "code,message,kind,fields",
    [
        (1062, "Duplicate entry 'a@x' for key 'things.email'", "conflict", []),
        (
            1452,
            "Cannot add or update a child row: a foreign key constraint fails "
            "(`db`.`things`, CONSTRAINT `fk` FOREIGN KEY (`parent_id`) "
            "REFERENCES `parents` (`id`))",
            "invalid_reference",
            ["parent_id"],
        ),
        (
            1451,
            "Cannot delete or update a parent row: a foreign key constraint fails",
            "still_referenced",
            [],
        ),
        (1048, "Column 'label' cannot be null", "missing_field", ["label"]),
        (
            1364,
            "Field 'label' doesn't have a default value",
            "missing_field",
            ["label"],
        ),
    ],
    ids=["duplicate", "foreign-key", "still-referenced", "null", "no-default"],
)
def test_mysql_violations(code, message, kind, fields) -> None:
    orig = _driver_error("pymysql.err", code, message)
    violation = violation_of(_wrapped(orig))
    assert violation is not None
    assert (violation.kind, violation.fields) == (kind, fields)


def test_an_unknown_mysql_code_is_not_classified() -> None:
    orig = _driver_error("pymysql.err", 3819, "Check constraint is violated")
    assert violation_of(_wrapped(orig)) is None
