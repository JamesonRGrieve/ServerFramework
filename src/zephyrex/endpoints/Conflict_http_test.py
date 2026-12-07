# SPDX-License-Identifier: AGPL-3.0-or-later
"""A create a unique key refuses answers 409 Conflict, not 500.

Regression (Zephyrex Server): a create hitting a unique index (seen with
provider_extensions' unique live index) answered 500 with the driver's
IntegrityError. Now the routes' shared error mapping turns a unique or
primary-key violation into a 409 naming the columns, the SQL never in the
body; a batch reports it per item, as it reports any other item's error.

The manager's create raises a real SQLAlchemy IntegrityError, from a real
unique violation on a SQLite table, when an item's name is ``dup``: the
route sees exactly what a duplicate row makes the database raise."""

from typing import Any, Dict, Iterator

import pytest
from sqlalchemy import Column, Integer, MetaData, String, Table, create_engine
from sqlalchemy.exc import IntegrityError

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.rota.BLL_Rota import RotaManager
from zephyrex.extensions.rota.EXT_Rota import EXT_Rota
from zephyrex.testing.factories import create_user

SQL_WORDS = ("INSERT", "UNIQUE", "constraint", "sqlite", "rotas.name", "dup")


def _unique_violation() -> IntegrityError:
    """A real one: a second row with the same name in a unique column."""
    engine = create_engine("sqlite://")
    rows = Table(
        "rotas",
        MetaData(),
        Column("id", Integer, primary_key=True),
        Column("name", String, unique=True),
    )
    rows.metadata.create_all(engine)
    try:
        with engine.begin() as connection:
            connection.execute(rows.insert(), [{"id": 1, "name": "dup"}])
            connection.execute(rows.insert(), [{"id": 2, "name": "dup"}])
    except IntegrityError as err:
        return err
    finally:
        engine.dispose()
    raise AssertionError("the duplicate was not refused")


class TestConflict(ExtensionServerMixin):
    extension_class = EXT_Rota

    @pytest.fixture(autouse=True)
    def _duplicates_conflict(self, monkeypatch) -> Iterator[None]:
        original = RotaManager.create

        def create(self: Any, **kwargs: Any) -> Any:
            if kwargs.get("name") == "dup":
                raise _unique_violation()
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

    def _no_sql(self, text: str) -> None:
        for word in SQL_WORDS:
            assert word not in text, text

    def test_a_duplicate_create_is_a_409_naming_the_column(self, server, owner):
        response = server.post(
            "/v1/rota", json={"rota": self._rota("dup")}, headers=self._headers(owner)
        )
        assert response.status_code == 409, response.text
        detail = response.json()["detail"]
        assert detail["code"] == "conflict"
        assert detail["fields"] == ["name"]
        self._no_sql(response.text.replace('"name"', ""))

    def test_a_duplicate_in_a_batch_is_that_items_409(self, server, owner):
        response = server.post(
            "/v1/rota",
            json={"rotas": [self._rota("fine"), self._rota("dup")]},
            headers=self._headers(owner),
        )
        assert response.status_code == 207, response.text
        body = response.json()
        assert body["successful_creates"] == 1
        (error,) = body["errors"]
        assert error["index"] == 1
        assert error["status_code"] == 409
        assert error["error"]["code"] == "conflict"
        self._no_sql(str(error).replace("'name'", ""))

    def test_a_batch_of_only_duplicates_is_a_409(self, server, owner):
        response = server.post(
            "/v1/rota",
            json={"rotas": [self._rota("dup"), self._rota("dup")]},
            headers=self._headers(owner),
        )
        assert response.status_code == 409, response.text
        assert response.json()["detail"]["code"] == "conflict"
