# SPDX-License-Identifier: AGPL-3.0-or-later
"""A message's prompt_id column exists whichever of ai_prompts and
conversations a database was given first.

ai_prompts' migration 003 adds ``messages.prompt_id`` only where the
messages table exists, and is recorded as applied either way. A database
migrated with ai_prompts alone and then given conversations got its
messages table without the column, and every message posted with a prompt
answered 500 ("table messages has no column named prompt_id")."""

import uuid
from typing import Any, Dict, List

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect

from zephyrex.pydantic2.sqlalchemy import prepare_test_registry
from zephyrex.testing.apps import built_app
from zephyrex.testing.factories import create_user
from zephyrex.testing.fixtures import CORE_COMPANION_EXTENSIONS


@pytest.fixture
def boot(monkeypatch, tmp_path):
    """Boot an app with the given extensions on one database file, the same
    for every boot in the test, disposed on the way out (the file stays)."""
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path))
    prefix = f"test.promptcolumn.{uuid.uuid4().hex[:10]}"

    def build(extensions: List[str]) -> Any:
        names = extensions + [
            c for c in CORE_COMPANION_EXTENSIONS if c not in extensions
        ]
        prepare_test_registry()
        return built_app(db_prefix=prefix, extensions=",".join(names))

    return build


def auth(user: Any) -> Dict[str, str]:
    return {"Authorization": f"Bearer {user.jwt}"}


def message_columns(app: Any) -> set:
    setup = app.state.model_registry.DB.manager._setup_engine
    engine = create_engine(setup.url.render_as_string(hide_password=False))
    try:
        return {c["name"] for c in inspect(engine).get_columns("messages")}
    finally:
        engine.dispose()


def test_conversations_given_after_ai_prompts_has_the_prompt_column(boot):
    with boot(["ai_prompts"]) as app:
        with TestClient(app):
            pass
    with boot(["ai_prompts", "conversations"]) as app:
        assert "prompt_id" in message_columns(app)
        with TestClient(app) as client:
            user = create_user(client)
            prompt = client.post(
                "/v1/prompt",
                json={"prompt": {"name": "Summarise", "content": "Summarise {TEXT}"}},
                headers=auth(user),
            )
            assert prompt.status_code == 201, prompt.text
            prompt_id = prompt.json()["prompt"]["id"]
            conversation = client.post(
                "/v1/conversation",
                json={"conversation": {"name": "Notes", "is_group_chat": True}},
                headers=auth(user),
            )
            assert conversation.status_code == 201, conversation.text
            posted = client.post(
                "/v1/message",
                json={
                    "message": {
                        "conversation_id": conversation.json()["conversation"]["id"],
                        "content": "hello",
                        "prompt_id": prompt_id,
                    }
                },
                headers=auth(user),
            )
            assert posted.status_code == 201, posted.text
            message_id = posted.json()["message"]["id"]
            read = client.get(f"/v1/message/{message_id}", headers=auth(user))
            assert read.status_code == 200, read.text
            assert read.json()["message"]["prompt_id"] == prompt_id
