# SPDX-License-Identifier: AGPL-3.0-or-later
"""A database migrated before reference columns were indexed gets the
indexes its models declare at boot; a column already indexed is left alone."""

from __future__ import annotations

from sqlalchemy import Column, ForeignKey, Index, MetaData, String, Table, create_engine
from sqlalchemy import inspect

from zephyrex.database.ReferenceIndexes import (
    ensure_reference_indexes,
    missing_reference_indexes,
)


def _old_schema(engine) -> None:
    """The tables as an older migration made them: no reference indexes."""
    old = MetaData()
    Table("chats", old, Column("id", String, primary_key=True))
    Table(
        "messages",
        old,
        Column("id", String, primary_key=True),
        Column("chat_id", String, ForeignKey("chats.id")),
        Column("author_id", String, ForeignKey("chats.id")),
    )
    old.create_all(engine)


def _models() -> MetaData:
    """The models now: both references indexed."""
    now = MetaData()
    Table("chats", now, Column("id", String, primary_key=True))
    Table(
        "messages",
        now,
        Column("id", String, primary_key=True),
        Column("chat_id", String, ForeignKey("chats.id"), index=True),
        Column("author_id", String, ForeignKey("chats.id"), index=True),
    )
    return now


def _indexed_columns(engine, table: str) -> set[str]:
    return {index["column_names"][0] for index in inspect(engine).get_indexes(table)}


def test_missing_reference_indexes_are_created_once():
    engine = create_engine("sqlite://")
    _old_schema(engine)
    models = _models()

    created = ensure_reference_indexes(engine, models)

    assert sorted(created) == ["ix_messages_author_id", "ix_messages_chat_id"]
    assert _indexed_columns(engine, "messages") == {"chat_id", "author_id"}
    assert ensure_reference_indexes(engine, models) == []


def test_a_column_already_indexed_by_another_name_is_left_alone():
    engine = create_engine("sqlite://")
    _old_schema(engine)
    hand_made = MetaData()
    table = Table("messages", hand_made, autoload_with=engine)
    Index("hand_made_chat", table.c.chat_id).create(engine)

    missing = missing_reference_indexes(engine, _models())

    assert [index.name for index in missing] == ["ix_messages_author_id"]


def test_the_switch_turns_the_step_off(monkeypatch):
    from zephyrex.lib import Environment

    monkeypatch.setattr(Environment.settings, "DB_ENSURE_REFERENCE_INDEXES", "false")
    engine = create_engine("sqlite://")
    _old_schema(engine)

    assert ensure_reference_indexes(engine, _models()) == []
    assert _indexed_columns(engine, "messages") == set()


def test_postgres_builds_the_index_concurrently():
    from sqlalchemy.dialects import postgresql

    from zephyrex.database.ReferenceIndexes import _create_sql

    index = [i for i in _models().tables["messages"].indexes][0]
    sql = _create_sql(index, postgresql.dialect())
    assert sql.startswith("CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_messages_")
