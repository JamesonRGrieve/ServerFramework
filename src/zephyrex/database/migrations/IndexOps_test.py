# SPDX-License-Identifier: AGPL-3.0-or-later
"""A migration's create_index leaves an index that is there alone, and
builds again one an interrupted concurrent build left invalid (PostgreSQL;
SQLite has none, so these name one as PostgreSQL's catalogue would)."""

from typing import Any, List

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from zephyrex.database.migrations import IndexOps


def _columns_after_create(invalid: bool, monkeypatch: Any) -> List[List[Any]]:
    """Index ix_t_a exists on the wrong column; create it on ``a``."""
    monkeypatch.setattr(IndexOps, "_is_invalid", lambda name: invalid)
    engine = sa.create_engine("sqlite://")
    with engine.begin() as connection:
        connection.exec_driver_sql("CREATE TABLE t (id INTEGER PRIMARY KEY, a INTEGER)")
        connection.exec_driver_sql("CREATE INDEX ix_t_a ON t (id)")
        with Operations.context(MigrationContext.configure(connection)):
            IndexOps.create_index("ix_t_a", "t", ["a"])
        indexes = sa.inspect(connection).get_indexes("t")
    return [list(index["column_names"]) for index in indexes]


def test_an_index_that_is_there_is_left_alone(monkeypatch):
    assert _columns_after_create(False, monkeypatch) == [["id"]]


def test_an_index_left_invalid_is_built_again(monkeypatch):
    assert _columns_after_create(True, monkeypatch) == [["a"]]


def test_only_postgres_has_invalid_indexes():
    engine = sa.create_engine("sqlite://")
    with engine.begin() as connection:
        with Operations.context(MigrationContext.configure(connection)):
            assert IndexOps._is_invalid("ix_anything") is False
