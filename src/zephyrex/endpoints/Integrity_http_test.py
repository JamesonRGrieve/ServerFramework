# SPDX-License-Identifier: AGPL-3.0-or-later
"""A write the database refuses for the caller's data answers as the
caller's error, not 500.

Regression (Zephyrex Server): a create hitting a unique index (seen with
provider_extensions' unique live index) answered 500 with the driver's
IntegrityError, and so did a missing foreign row or a NULL required column.
Now the routes' shared error mapping answers a unique or primary-key clash
409 ``conflict``, a missing foreign row 422 ``invalid_reference`` and a NULL
required column 422 ``missing_field``, naming the columns when the driver
does, the SQL never in the body; a batch reports each per item, as it
reports any other item's error.

The manager's create raises what the database would, chosen by the item's
name: real SQLAlchemy errors from real violations on a SQLite table
(``dup``, ``orphan``, ``blank``), and PostgreSQL's foreign-key error shaped
as psycopg raises it (``pg-orphan``), as SQLite does not name the column."""

from typing import Any, Callable, Dict, Iterator

import pytest
from sqlalchemy import (
    Column,
    ForeignKey,
    Integer,
    MetaData,
    String,
    Table,
    create_engine,
    event,
)
from sqlalchemy.exc import IntegrityError

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.rota.BLL_Rota import RotaManager
from zephyrex.extensions.rota.EXT_Rota import EXT_Rota
from zephyrex.testing.factories import create_user

SQL_WORDS = (
    "INSERT",
    "UNIQUE",
    "FOREIGN",
    "NOT NULL",
    "constraint",
    "sqlite",
    "rotas",
    "teams",
    "dup",
    "orphan",
    "missing-team",
)


def _sqlite_violation(row: Dict[str, Any]) -> IntegrityError:
    """A real one: ``row`` inserted after a first row, under foreign keys,
    a unique ``name`` and a NOT NULL ``label``."""
    engine = create_engine("sqlite://")

    @event.listens_for(engine, "connect")
    def _foreign_keys(connection: Any, _record: Any) -> None:
        connection.execute("PRAGMA foreign_keys=ON")

    metadata = MetaData()
    Table("teams", metadata, Column("id", String, primary_key=True))
    rows = Table(
        "rotas",
        metadata,
        Column("id", Integer, primary_key=True),
        Column("name", String, unique=True),
        Column("label", String, nullable=False),
        Column("team_id", String, ForeignKey("teams.id")),
    )
    metadata.create_all(engine)
    try:
        with engine.begin() as connection:
            connection.execute(rows.insert(), [{"id": 1, "name": "dup", "label": "a"}])
            connection.execute(rows.insert(), [{"id": 2, "label": "b", **row}])
    except IntegrityError as err:
        return err
    finally:
        engine.dispose()
    raise AssertionError(f"{row} was not refused")


def _postgres_missing_team() -> IntegrityError:
    """PostgreSQL's foreign-key error as psycopg raises it, which (unlike
    SQLite's) names the column."""
    cls = type("IntegrityError", (Exception,), {"__module__": "psycopg.errors"})
    orig = cls('insert or update on table "rotas" violates foreign key constraint')
    detail = 'Key (team_id)=(missing-team) is not present in table "teams".'
    setattr(orig, "sqlstate", "23503")
    setattr(orig, "diag", type("Diag", (), {"message_detail": detail})())
    return IntegrityError("INSERT INTO rotas ...", {}, orig)


REFUSALS: Dict[str, Callable[[], IntegrityError]] = {
    "dup": lambda: _sqlite_violation({"name": "dup"}),
    "orphan": lambda: _sqlite_violation({"name": "x", "team_id": "missing-team"}),
    "blank": lambda: _sqlite_violation({"name": "y", "label": None}),
    "pg-orphan": _postgres_missing_team,
}


class TestIntegrityRefusals(ExtensionServerMixin):
    extension_class = EXT_Rota

    @pytest.fixture(autouse=True)
    def _database_refuses(self, monkeypatch) -> Iterator[None]:
        original = RotaManager.create

        def create(self: Any, **kwargs: Any) -> Any:
            refusal = REFUSALS.get(str(kwargs.get("name")))
            if refusal is not None:
                raise refusal()
            return original(self, **kwargs)

        monkeypatch.setattr(RotaManager, "create", create)
        yield

    @pytest.fixture(scope="class")
    def owner(self, server) -> Any:
        return create_user(server)

    @staticmethod
    def _headers(user: Any) -> Dict[str, str]:
        return {"Authorization": f"Bearer {user.jwt}"}

    @staticmethod
    def _rota(name: str) -> Dict[str, Any]:
        return {"name": name, "cycle_days": 2, "starts_on": "2026-06-01"}

    @staticmethod
    def _no_sql(detail: Dict[str, Any]) -> None:
        said = str({k: v for k, v in detail.items() if k != "fields"})
        for word in SQL_WORDS:
            assert word not in said, said

    @pytest.mark.parametrize(
        "name,status,code,fields",
        [
            ("dup", 409, "conflict", ["name"]),
            ("orphan", 422, "invalid_reference", None),
            ("pg-orphan", 422, "invalid_reference", ["team_id"]),
            ("blank", 422, "missing_field", ["label"]),
        ],
    )
    def test_a_refused_create_is_the_callers_error(
        self, server, owner, name, status, code, fields
    ):
        response = server.post(
            "/v1/rota", json={"rota": self._rota(name)}, headers=self._headers(owner)
        )
        assert response.status_code == status, response.text
        detail = response.json()["detail"]
        assert detail["code"] == code
        assert detail.get("fields") == fields
        self._no_sql(detail)

    @pytest.mark.parametrize(
        "name,status,code",
        [
            ("dup", 409, "conflict"),
            ("orphan", 422, "invalid_reference"),
            ("pg-orphan", 422, "invalid_reference"),
            ("blank", 422, "missing_field"),
        ],
    )
    def test_a_refused_item_in_a_batch_is_that_items_error(
        self, server, owner, name, status, code
    ):
        response = server.post(
            "/v1/rota",
            json={"rotas": [self._rota(f"fine-{name}"), self._rota(name)]},
            headers=self._headers(owner),
        )
        assert response.status_code == 207, response.text
        body = response.json()
        assert body["successful_creates"] == 1
        (error,) = body["errors"]
        assert error["index"] == 1
        assert error["status_code"] == status
        assert error["error"]["code"] == code
        self._no_sql(error["error"])

    def test_a_batch_of_only_refused_items_answers_as_its_first(self, server, owner):
        response = server.post(
            "/v1/rota",
            json={"rotas": [self._rota("dup"), self._rota("blank")]},
            headers=self._headers(owner),
        )
        assert response.status_code == 409, response.text
        assert response.json()["detail"]["code"] == "conflict"
