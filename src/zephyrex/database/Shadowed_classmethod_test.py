# SPDX-License-Identifier: AGPL-3.0-or-later
"""A model field named like a BaseMixin classmethod (``count``) shadows it
on the DB class; ``db_call`` still reaches the method, and building such a
model warns, naming the model and the field."""

import uuid
from typing import Any, List

import pytest
from sqlalchemy import Column, Integer, String
from sqlalchemy.orm import declarative_base

from zephyrex.database import AbstractDatabaseEntity
from zephyrex.database.AbstractDatabaseEntity import BaseMixin, UpdateMixin, db_call
from zephyrex.lib.Environment import env


def test_db_call_reaches_a_classmethod_a_column_shadows() -> None:
    class Stock(BaseMixin):
        count = 3  # the column, as far as attribute lookup goes

    assert db_call(Stock, "count").__func__ is BaseMixin.__dict__["count"].__func__
    assert db_call(Stock, "list").__self__ is Stock
    with pytest.raises(AttributeError):
        db_call(Stock, "no_such_method")


def test_building_a_model_with_a_count_column_warns_naming_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    warnings: List[str] = []
    monkeypatch.setattr(
        AbstractDatabaseEntity.logger,
        "warning",
        lambda message, *args: warnings.append(message % args),
    )
    base = declarative_base()

    class Shelf(base, BaseMixin, UpdateMixin):  # type: ignore[valid-type, misc]
        __tablename__ = f"shadow_shelves_{uuid.uuid4().hex[:6]}"
        id = Column(String, primary_key=True)
        name = Column(String)
        count = Column(Integer)

    assert len(warnings) == 1
    assert warnings[0].startswith("Shelf: field(s) count shadow")
    # The column is what the class attribute reaches; the method is not lost.
    assert not callable(Shelf.count)
    assert callable(db_call(Shelf, "count"))


def test_the_crud_classmethods_work_on_a_count_column_model(
    model_registry: Any,
) -> None:
    """count, list, get and exists through db_call on a real table with a
    ``count`` column (on a base of its own, so the app's metadata is left
    as it is)."""
    base = declarative_base()

    class Bin(base, BaseMixin, UpdateMixin):  # type: ignore[valid-type, misc]
        __tablename__ = f"shadow_bins_{uuid.uuid4().hex[:6]}"
        id = Column(String, primary_key=True)
        name = Column(String)
        count = Column(Integer)

    engine = model_registry.DB.manager.get_setup_engine()
    Bin.__table__.create(engine)
    root = env("ROOT_ID")
    created = db_call(Bin, "create")(
        root, model_registry, return_type="db", name="nails", count=40
    )
    assert db_call(Bin, "count")(root, model_registry) == 1
    listed = db_call(Bin, "list")(root, model_registry, return_type="db")
    assert [row.count for row in listed] == [40]
    got = db_call(Bin, "get")(root, model_registry, return_type="db", id=created.id)
    assert got.count == 40
    assert db_call(Bin, "exists")(root, model_registry, id=created.id)
    Bin.__table__.drop(engine)
