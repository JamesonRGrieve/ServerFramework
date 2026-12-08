# SPDX-License-Identifier: AGPL-3.0-or-later
"""The boot step that gives an existing table the columns extensions add to
it (ExtensionColumns): added as the model declares them, refused where the
rows already there could hold nothing, and nothing done to a table the
database does not have yet."""

import threading
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest
from sqlalchemy import (
    Column,
    ForeignKey,
    Integer,
    MetaData,
    String,
    Table,
    create_engine,
    inspect,
)
from sqlalchemy.exc import OperationalError

from zephyrex.database import ExtensionColumns
from zephyrex.database.ExtensionColumns import (
    ensure_extension_columns,
    missing_extension_columns,
)


class Messages:
    """The extended model (conversations' messages)."""


def _extension(*fields: str) -> type:
    """An extension class in ai_prompts adding ``fields``."""
    return type(
        "MessagePromptExtension",
        (),
        {
            "__module__": "zephyrex.extensions.ai_prompts.BLL_AI_Prompts",
            "model_fields": {name: None for name in fields},
        },
    )


@pytest.fixture
def database(tmp_path):
    """A database with prompts and a bare messages table, and the models'
    messages table with what extensions add to it."""
    engine = create_engine(f"sqlite:///{tmp_path / 'columns.db'}")
    bare = MetaData()
    Table("prompts", bare, Column("id", String, primary_key=True))
    Table("messages", bare, Column("id", String, primary_key=True))
    bare.create_all(engine)

    models = MetaData()
    Table("prompts", models, Column("id", String, primary_key=True))
    messages = Table(
        "messages",
        models,
        Column("id", String, primary_key=True),
        Column(
            "prompt_id",
            String,
            ForeignKey("prompts.id"),
            nullable=True,
            comment="ID of the prompt used to generate this message",
        ),
        Column("score", Integer, nullable=False),
    )
    db_models: Dict[Any, Any] = {Messages: SimpleNamespace(__table__=messages)}
    yield engine, db_models
    engine.dispose()


def _columns(engine) -> set:
    return {column["name"] for column in inspect(engine).get_columns("messages")}


def test_a_missing_nullable_column_is_added_with_its_reference(database):
    engine, db_models = database
    added = ensure_extension_columns(
        engine, {Messages: [_extension("prompt_id")]}, db_models
    )
    assert added == ["messages.prompt_id"]
    assert "prompt_id" in _columns(engine)
    references = inspect(engine).get_foreign_keys("messages")
    assert [(r["constrained_columns"], r["referred_table"]) for r in references] == [
        (["prompt_id"], "prompts")
    ]
    # A second boot finds nothing to add.
    assert (
        ensure_extension_columns(
            engine, {Messages: [_extension("prompt_id")]}, db_models
        )
        == []
    )


def test_a_missing_not_null_column_without_a_default_refuses_the_boot(database):
    engine, db_models = database
    with pytest.raises(RuntimeError, match=r"ai_prompts: messages\.score"):
        ensure_extension_columns(
            engine, {Messages: [_extension("prompt_id", "score")]}, db_models
        )
    # Nothing was added: the refusal comes before any change.
    assert "prompt_id" not in _columns(engine)


def test_a_table_the_database_lacks_is_left_to_what_makes_it(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'empty.db'}")
    models = MetaData()
    messages = Table(
        "messages",
        models,
        Column("id", String, primary_key=True),
        Column("prompt_id", String, nullable=True),
    )
    try:
        assert (
            missing_extension_columns(
                engine,
                {Messages: [_extension("prompt_id")]},
                {Messages: SimpleNamespace(__table__=messages)},
            )
            == []
        )
    finally:
        engine.dispose()


class _Log:
    def __init__(self) -> None:
        self.warnings: List[str] = []

    def warning(self, message: str) -> None:
        self.warnings.append(message)


def test_nothing_missing_does_nothing_and_logs_nothing(database, monkeypatch):
    engine, db_models = database
    log = _Log()
    monkeypatch.setattr(ExtensionColumns, "logger", log)
    ensure_extension_columns(engine, {Messages: [_extension("prompt_id")]}, db_models)
    assert len(log.warnings) == 1
    # A normal boot: the column is there.
    assert (
        ensure_extension_columns(
            engine, {Messages: [_extension("prompt_id")]}, db_models
        )
        == []
    )
    assert len(log.warnings) == 1


def test_a_column_another_boot_added_meanwhile_is_taken_as_added(database, monkeypatch):
    """Two processes booting together both found the column missing; the
    second's ALTER meets the first's column."""
    engine, db_models = database
    extensions = {Messages: [_extension("prompt_id")]}
    stale = missing_extension_columns(engine, extensions, db_models)
    ensure_extension_columns(engine, extensions, db_models)
    log = _Log()
    monkeypatch.setattr(ExtensionColumns, "logger", log)
    monkeypatch.setattr(
        ExtensionColumns, "missing_extension_columns", lambda *args: stale
    )
    assert ensure_extension_columns(engine, extensions, db_models) == []
    assert log.warnings == []
    assert "prompt_id" in _columns(engine)


def test_two_boots_at_once_add_the_column_once(database):
    engine, db_models = database
    extensions = {Messages: [_extension("prompt_id")]}
    start = threading.Barrier(2)
    results: List[Any] = []

    def boot() -> None:
        start.wait()
        try:
            results.append(ensure_extension_columns(engine, extensions, db_models))
        except Exception as exc:  # noqa: BLE001
            results.append(exc)

    threads = [threading.Thread(target=boot) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert len(results) == 2
    assert not [r for r in results if isinstance(r, Exception)], results
    # One of them added it; the other found it added.
    assert sorted(results) == [[], ["messages.prompt_id"]]
    assert "prompt_id" in _columns(engine)


def test_a_database_that_refuses_the_alter_names_the_sql(database, monkeypatch):
    engine, db_models = database

    def refuse(*args: Any) -> bool:
        raise OperationalError(
            "ALTER TABLE messages ADD COLUMN prompt_id VARCHAR",
            {},
            Exception("permission denied for table messages"),
        )

    monkeypatch.setattr(ExtensionColumns, "_add", refuse)
    with pytest.raises(RuntimeError) as refused:
        ensure_extension_columns(
            engine, {Messages: [_extension("prompt_id")]}, db_models
        )
    message = str(refused.value)
    assert "messages.prompt_id" in message and "ai_prompts" in message
    assert "permission denied" in message
    assert "ALTER TABLE messages ADD COLUMN prompt_id" in message


def test_the_step_can_be_turned_off(database, monkeypatch):
    engine, db_models = database
    monkeypatch.setenv("DB_ENSURE_EXTENSION_COLUMNS", "false")
    assert (
        ensure_extension_columns(
            engine, {Messages: [_extension("prompt_id")]}, db_models
        )
        == []
    )
    assert "prompt_id" not in _columns(engine)
