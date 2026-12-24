# SPDX-License-Identifier: AGPL-3.0-or-later
"""A database migrated before reference columns were indexed gets the
indexes its models declare at boot; a column already indexed is left alone."""

from __future__ import annotations

from sqlalchemy import Column, ForeignKey, Index, MetaData, String, Table, create_engine
from sqlalchemy import inspect

from contextlib import contextmanager

from sqlalchemy import event

from zephyrex.database import ReferenceIndexes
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


# An interrupted CREATE INDEX CONCURRENTLY leaves an invalid index that
# PostgreSQL maintains on every write and never reads (RPG's dev database,
# 2026-12-24: 35 of them). SQLite has none, so these name one as PostgreSQL's
# catalogue would.


def _indexed(engine, invalid, monkeypatch) -> list[str]:
    """Ensure the models' indexes with ``invalid`` reported invalid; the
    statements that dropped an index."""
    monkeypatch.setattr(ReferenceIndexes, "invalid_indexes", lambda _: invalid)
    dropped: list[str] = []

    def seen(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("DROP INDEX"):
            dropped.append(statement)

    event.listen(engine, "before_cursor_execute", seen)
    try:
        ensure_reference_indexes(engine, _models())
    finally:
        event.remove(engine, "before_cursor_execute", seen)
    return dropped


def _built(engine) -> MetaData:
    models = _models()
    _old_schema(engine)
    ensure_reference_indexes(engine, models)
    return models


def test_an_invalid_index_covers_nothing():
    engine = create_engine("sqlite://")
    models = _built(engine)

    missing = missing_reference_indexes(
        engine, models, {"messages": {"ix_messages_chat_id"}}
    )

    assert [index.name for index in missing] == ["ix_messages_chat_id"]


def test_a_declared_index_left_invalid_is_rebuilt(monkeypatch):
    engine = create_engine("sqlite://")
    _built(engine)

    dropped = _indexed(engine, {"messages": {"ix_messages_chat_id"}}, monkeypatch)

    assert dropped == ["DROP INDEX IF EXISTS ix_messages_chat_id"]
    assert _indexed_columns(engine, "messages") == {"chat_id", "author_id"}


def test_a_reindex_leftover_is_dropped(monkeypatch):
    engine = create_engine("sqlite://")
    _built(engine)
    table = Table("messages", MetaData(), autoload_with=engine)
    Index("ix_messages_chat_id_ccnew", table.c.chat_id).create(engine)

    dropped = _indexed(engine, {"messages": {"ix_messages_chat_id_ccnew"}}, monkeypatch)

    assert dropped == ["DROP INDEX IF EXISTS ix_messages_chat_id_ccnew"]
    names = {index["name"] for index in inspect(engine).get_indexes("messages")}
    assert names == {"ix_messages_chat_id", "ix_messages_author_id"}


def test_an_invalid_index_the_models_do_not_declare_is_left(monkeypatch):
    engine = create_engine("sqlite://")
    _built(engine)
    table = Table("messages", MetaData(), autoload_with=engine)
    Index("hand_made_chat", table.c.chat_id).create(engine)

    warned: list[str] = []
    monkeypatch.setattr(ReferenceIndexes.logger, "warning", warned.append)

    assert _indexed(engine, {"messages": {"hand_made_chat"}}, monkeypatch) == []
    names = {index["name"] for index in inspect(engine).get_indexes("messages")}
    assert "hand_made_chat" in names
    assert warned == ["Invalid index(es) left as they are: hand_made_chat"]


def test_a_worker_without_the_lock_leaves_the_step_to_the_one_with_it(
    monkeypatch,
):
    @contextmanager
    def taken(_engine):
        yield False

    monkeypatch.setattr(ReferenceIndexes, "_one_worker", taken)
    engine = create_engine("sqlite://")
    _old_schema(engine)

    assert ensure_reference_indexes(engine, _models()) == []
    assert _indexed_columns(engine, "messages") == set()


def test_postgres_drops_the_index_concurrently():
    from sqlalchemy.dialects import postgresql

    from zephyrex.database.ReferenceIndexes import _drop_sql

    assert (
        _drop_sql("ix_messages_chat_id", postgresql.dialect())
        == "DROP INDEX CONCURRENTLY IF EXISTS ix_messages_chat_id"
    )
