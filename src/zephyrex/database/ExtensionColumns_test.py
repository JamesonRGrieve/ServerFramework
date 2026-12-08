# SPDX-License-Identifier: AGPL-3.0-or-later
"""The boot step that gives an existing table the columns extensions add to
it (ExtensionColumns): added as the model declares them, refused where the
rows already there could hold nothing, and nothing done to a table the
database does not have yet."""

from types import SimpleNamespace
from typing import Any, Dict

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
