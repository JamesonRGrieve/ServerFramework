# SPDX-License-Identifier: AGPL-3.0-or-later
"""A person's birth_date is ``YYYY-MM-DD``, or ``--MM-DD`` when the year is
unknown, over the API; anything else is a 422. A birthday without a year
exports to GEDCOM and imports from it (its reminder: Reminders_test).
Migration 003 turns stored datetimes into dates, and back.

This file imports nothing the change adds, so on the code before it each test
fails on its own."""

import importlib.util
import logging
import uuid
from datetime import datetime
from pathlib import Path
from types import ModuleType
from typing import Any, Dict, Iterator

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import (
    Column,
    DateTime,
    ForeignKey,
    MetaData,
    String,
    Table,
    create_engine,
    event,
    inspect,
    select,
)
from sqlalchemy.engine import Connection

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.genealogy.EXT_Genealogy import EXT_Genealogy
from zephyrex.testing.factories import create_user, current_if_match

MIGRATION = Path(__file__).parent / "migrations" / "versions" / "003_birth_date_text.py"


def _headers(user: Any) -> Dict[str, str]:
    return {"Authorization": f"Bearer {user.jwt}"}


class TestTheAPI(ExtensionServerMixin):
    extension_class = EXT_Genealogy

    @staticmethod
    def _create(server: Any, user: Any, birth_date: Any) -> Any:
        return server.post(
            "/v1/person",
            json={"person": {"name": f"P {uuid.uuid4()}", "birth_date": birth_date}},
            headers=_headers(user),
        )

    @staticmethod
    def _read(server: Any, user: Any, person_id: str) -> Any:
        response = server.get(f"/v1/person/{person_id}", headers=_headers(user))
        assert response.status_code == 200, response.text
        return response.json()["person"]["birth_date"]

    @pytest.mark.parametrize("sent", ["--07-12", "1990-07-12", "--02-29"])
    def test_a_birthday_with_or_without_its_year(self, server: Any, sent: str) -> None:
        user = create_user(server)
        made = self._create(server, user, sent)
        assert made.status_code == 201, made.text
        assert made.json()["person"]["birth_date"] == sent
        assert self._read(server, user, made.json()["person"]["id"]) == sent

    def test_no_birthday(self, server: Any) -> None:
        user = create_user(server)
        made = self._create(server, user, None)
        assert made.status_code == 201, made.text
        assert made.json()["person"]["birth_date"] is None

    @pytest.mark.parametrize(
        "sent",
        [
            "1990-07-12T00:00:00",  # a datetime: no longer
            "1990-07-12T00:00:00+02:00",
            "--02-30",  # no such day, any year
            "2023-02-29",  # no such day that year
            "--13-01",
            "--7-12",
            "12/07/1990",
            "07-12",
            "not a date",
            19900712,
        ],
    )
    def test_anything_else_is_refused(self, server: Any, sent: Any) -> None:
        user = create_user(server)
        response = self._create(server, user, sent)
        assert response.status_code == 422, response.text

    def test_an_update_can_drop_the_year(self, server: Any) -> None:
        user = create_user(server)
        person_id = self._create(server, user, "1990-07-12").json()["person"]["id"]
        headers = _headers(user)
        headers.update(current_if_match(server, f"/v1/person/{person_id}", headers))
        response = server.put(
            f"/v1/person/{person_id}",
            json={"person": {"birth_date": "--07-12"}},
            headers=headers,
        )
        assert response.status_code == 200, response.text
        assert self._read(server, user, person_id) == "--07-12"

    def test_an_update_is_checked_too(self, server: Any) -> None:
        user = create_user(server)
        person_id = self._create(server, user, "1990-07-12").json()["person"]["id"]
        headers = _headers(user)
        headers.update(current_if_match(server, f"/v1/person/{person_id}", headers))
        response = server.put(
            f"/v1/person/{person_id}",
            json={"person": {"birth_date": "--02-30"}},
            headers=headers,
        )
        assert response.status_code == 422, response.text
        assert self._read(server, user, person_id) == "1990-07-12"

    def test_gedcom_writes_a_birthday_without_a_year_as_a_phrase(
        self, server: Any
    ) -> None:
        user = create_user(server)
        assert self._create(server, user, "--07-12").status_code == 201
        assert self._create(server, user, "1990-03-05").status_code == 201
        text = server.get("/v1/person/gedcom", headers=_headers(user)).text
        assert "2 DATE (12 JUL)" in text
        assert "2 DATE 5 MAR 1990" in text

    def test_gedcom_reads_a_birthday_without_a_year(self, server: Any) -> None:
        user = create_user(server)
        gedcom = "\n".join(
            [
                "0 HEAD",
                "1 GEDC",
                "2 VERS 5.5.1",
                "0 @I1@ INDI",
                "1 NAME Kit /Yearless/",
                "1 BIRT",
                "2 DATE 12 JUL",
                "0 @I2@ INDI",
                "1 NAME Pat /Phrase/",
                "1 BIRT",
                "2 DATE (5 MAR)",
                "0 TRLR",
            ]
        )
        response = server.post(
            "/v1/person/gedcom", json={"gedcom": gedcom}, headers=_headers(user)
        )
        assert response.status_code in (200, 201), response.text
        listed = server.get("/v1/person", headers=_headers(user)).json()
        people = next(v for v in listed.values() if isinstance(v, list))
        by_name = {p["name"]: p for p in people}
        assert by_name["Kit Yearless"]["birth_date"] == "--07-12"
        assert by_name["Pat Phrase"]["birth_date"] == "--03-05"
        # Kept as the date, not as a note.
        assert not by_name["Kit Yearless"].get("description")


# -- Migration 003, on SQLite --------------------------------------------------


@pytest.fixture
def migration() -> ModuleType:
    spec = importlib.util.spec_from_file_location("genealogy_003", MIGRATION)
    assert spec is not None and spec.loader is not None, MIGRATION
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def database() -> Iterator[Connection]:
    """``persons`` as migrations 001 and 002 left it (the columns this one
    touches), referenced by ``relationships``, foreign keys enforced."""
    engine = create_engine("sqlite://")
    event.listen(
        engine, "connect", lambda conn, _: conn.execute("PRAGMA foreign_keys=ON")
    )
    with engine.connect() as connection:
        yield connection
    engine.dispose()


def _tables(birth_type: Any) -> Any:
    metadata = MetaData()
    persons = Table(
        "persons",
        metadata,
        Column("id", String, primary_key=True),
        Column("name", String),
        Column("birth_date", birth_type, nullable=True),
        Column("death_date", DateTime, nullable=True),
    )
    relationships = Table(
        "relationships",
        metadata,
        Column("id", String, primary_key=True),
        Column("person_id", String, ForeignKey("persons.id")),
    )
    return metadata, persons, relationships


def _begin(connection: Connection) -> Any:
    """A transaction of its own: a read since the last one autobegan one
    (SQLAlchemy 2), which ``begin()`` refuses to nest, so end it first."""
    if connection.in_transaction():
        connection.commit()
    return connection.begin()


def _run(connection: Connection, step: Any) -> None:
    with _begin(connection):
        with Operations.context(MigrationContext.configure(connection)):
            step()


def _birth_dates(connection: Connection, birth_type: Any) -> Dict[str, Any]:
    _, persons, _ = _tables(birth_type)
    return {
        row.id: row.birth_date
        for row in connection.execute(select(persons.c.id, persons.c.birth_date))
    }


def test_the_migration_keeps_each_date_and_back(
    migration: ModuleType, database: Connection, caplog: pytest.LogCaptureFixture
) -> None:
    metadata, persons, relationships = _tables(DateTime)
    with database.begin():
        metadata.create_all(database)
        database.execute(
            persons.insert(),
            [
                # Every row names every column: an executemany takes its
                # columns from the first row, and drops the rest.
                {
                    "id": "midnight",
                    "name": "A",
                    "birth_date": datetime(1990, 7, 12),
                    "death_date": None,
                },
                {
                    "id": "timed",
                    "name": "B",
                    "birth_date": datetime(1985, 1, 31, 13, 45),
                    "death_date": datetime(2020, 1, 1),
                },
                {"id": "unknown", "name": "C", "birth_date": None, "death_date": None},
            ],
        )
        database.execute(
            relationships.insert(), [{"id": "tie", "person_id": "midnight"}]
        )

    with caplog.at_level(logging.WARNING):
        _run(database, migration.upgrade)
    assert _birth_dates(database, String) == {
        "midnight": "1990-07-12",
        "timed": "1985-01-31",
        "unknown": None,
    }
    assert "1 birth date(s) had a time of day" in caplog.text
    column = {c["name"]: c for c in inspect(database).get_columns("persons")}
    assert isinstance(column["birth_date"]["type"], String)
    assert "birth_date_swap" not in column
    # The table was not rebuilt: what references it, and the rest, stand.
    assert database.execute(select(relationships.c.person_id)).scalar() == "midnight"
    _, text_persons, _ = _tables(String)
    with _begin(database):
        database.execute(
            text_persons.insert(),
            [{"id": "yearless", "name": "D", "birth_date": "--03-05"}],
        )

    caplog.clear()
    with caplog.at_level(logging.WARNING):
        _run(database, migration.downgrade)
    assert _birth_dates(database, DateTime) == {
        "midnight": datetime(1990, 7, 12),
        "timed": datetime(1985, 1, 31),
        "unknown": None,
        "yearless": None,
    }
    assert "1 birthday(s) without a year" in caplog.text
    column = {c["name"]: c for c in inspect(database).get_columns("persons")}
    assert isinstance(column["birth_date"]["type"], DateTime)
    deaths = database.execute(
        select(persons.c.death_date).where(persons.c.id == "timed")
    )
    assert deaths.scalar() == datetime(2020, 1, 1)


def test_an_empty_table_migrates(migration: ModuleType, database: Connection) -> None:
    metadata, _, _ = _tables(DateTime)
    with database.begin():
        metadata.create_all(database)
    _run(database, migration.upgrade)
    _run(database, migration.downgrade)
    _run(database, migration.upgrade)
    assert _birth_dates(database, String) == {}
