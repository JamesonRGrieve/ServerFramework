# SPDX-License-Identifier: AGPL-3.0-or-later
"""An extension's fields reach the responses of the app that loads it, and
only that app, however many apps the process builds before or after.

A model's Network (its request and response envelopes) was generated once
and kept on the model class, which every app in a process shares. An app
built without an extension left a Network without its fields; a later app
that loaded the extension stored them but returned none (ai_prompts'
``prompt_id`` on conversations' messages, found by its integration test
under xdist). The other way round, an app built after one that loaded the
extension kept the extension's fields on the model's nested Create. Tests
build many apps in one process, and so does a hot reload.

A reset puts every class it restores back in place: a field list assigned
to a class shadows the field lists of all its subclasses (pydantic's
``model_fields`` is no data descriptor), so a reset that assigned one
stripped the extended model's subclasses (factories.UserWithJWT lost
``jwt``) and, through an inherited nested class, every model built on it
(users lost ``email``). It also takes away the class attributes the
extension set, and nothing else.

What an app's includes reach is remembered per committed registry, not
per shared class."""

import uuid
from typing import Any, Dict, Optional, Tuple

import pytest
from fastapi.testclient import TestClient

from zephyrex.pydantic2.sqlalchemy import (
    _apply_model_extension,
    prepare_test_registry,
    reset_extension_system,
)
from zephyrex.testing.apps import built_app
from zephyrex.testing.factories import create_user
from zephyrex.testing.fixtures import CORE_COMPANION_EXTENSIONS

CONVERSATIONS = ["conversations"]
WITH_PROMPTS = ["ai_prompts", "conversations"]


@pytest.fixture
def app_with(monkeypatch, tmp_path):
    """Build an app with the given extensions on databases of its own, as
    a test server does, disposed on the way out."""
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path))

    def build(extensions) -> Any:
        names = list(extensions) + [
            c for c in CORE_COMPANION_EXTENSIONS if c not in extensions
        ]
        prepare_test_registry()
        return built_app(
            db_prefix=f"test.rebuild.{uuid.uuid4().hex[:10]}",
            extensions=",".join(names),
        )

    return build


def auth(user: Any) -> Dict[str, str]:
    return {"Authorization": f"Bearer {user.jwt}"}


def post_message(
    client: TestClient, prompt_id: Optional[str] = None, own_prompt: bool = False
) -> Tuple[Dict[str, Any], Optional[str]]:
    """A message posted by a new user in a new conversation, as returned,
    and the prompt_id it was posted with (with ``own_prompt``, a prompt of
    the poster's, made first)."""
    user = create_user(client)
    conversation = client.post(
        "/v1/conversation",
        json={"conversation": {"name": "Notes", "is_group_chat": True}},
        headers=auth(user),
    )
    assert conversation.status_code == 201, conversation.text
    if own_prompt:
        prompt = client.post(
            "/v1/prompt",
            json={"prompt": {"name": "Summarise", "content": "Summarise {TEXT}"}},
            headers=auth(user),
        )
        assert prompt.status_code == 201, prompt.text
        prompt_id = prompt.json()["prompt"]["id"]
    extra = {} if prompt_id is None else {"prompt_id": prompt_id}
    posted = client.post(
        "/v1/message",
        json={
            "message": {
                "conversation_id": conversation.json()["conversation"]["id"],
                "content": "hello",
                **extra,
            }
        },
        headers=auth(user),
    )
    assert posted.status_code == 201, posted.text
    message: Dict[str, Any] = posted.json()["message"]
    return message, prompt_id


def test_an_app_built_after_one_without_the_extension_returns_its_fields(app_with):
    with app_with(CONVERSATIONS) as app:
        with TestClient(app) as client:
            message, _ = post_message(client)
            assert "prompt_id" not in message
    with app_with(WITH_PROMPTS) as app:
        with TestClient(app) as client:
            message, sent = post_message(client, own_prompt=True)
    assert sent and message.get("prompt_id") == sent


def test_an_app_built_after_one_with_the_extension_has_none_of_its_fields(
    app_with,
):
    with app_with(WITH_PROMPTS) as app:
        with TestClient(app) as client:
            message, sent = post_message(client, own_prompt=True)
            assert sent and message.get("prompt_id") == sent
    with app_with(CONVERSATIONS) as app:
        with TestClient(app) as client:
            # The body's prompt_id is no field here: ignored, not stored.
            message, _ = post_message(client, prompt_id=str(uuid.uuid4()))
    assert "prompt_id" not in message


def test_a_reset_leaves_every_other_class_its_own_fields():
    from zephyrex.extensions.payment.BLL_Payment import Payment_UserModel
    from zephyrex.logic.BLL_Auth import UserCredentialModel, UserModel
    from zephyrex.testing.factories import UserWithJWT

    prepare_test_registry()
    # UserCredentialModel is built on UserModel.Reference, a nested class an
    # extension may change; UserWithJWT subclasses the extended model itself.
    classes = (UserModel, UserWithJWT, UserCredentialModel)
    before = {cls: set(cls.model_fields) for cls in classes}
    attributes = set(vars(UserModel))
    assert "jwt" in before[UserWithJWT] and "email" in before[UserModel]
    try:
        _apply_model_extension(UserModel, Payment_UserModel)
        assert "external_payment_id" in UserModel.model_fields
        assert set(vars(UserModel)) - attributes, "the extension set nothing"
    finally:
        reset_extension_system()
    assert {cls: set(cls.model_fields) for cls in classes} == before
    # Nor any attribute the extension set on the class (a field's default,
    # the record of applied fields).
    assert set(vars(UserModel)) - attributes == set()


def test_an_include_names_the_model_of_the_app_that_serves_it(app_with):
    """An include's model decides which of the included object's fields
    the requester may see. ai_prompts' prompts have a ``messages`` include
    only in an app that also loads conversations; an app built after one
    without it found no model, and its included messages went out without
    their field rules."""
    from zephyrex.extensions.ai_prompts.BLL_AI_Prompts import PromptModel
    from zephyrex.pydantic2.fastapi.resource import _included_model_finder

    with app_with(["ai_prompts"]) as app:
        registry = app.state.model_registry
        assert _included_model_finder(PromptModel, registry)("messages") is None
    with app_with(WITH_PROMPTS) as app:
        registry = app.state.model_registry
        found = _included_model_finder(PromptModel, registry)("messages")
    assert found is not None and found.__name__ == "MessageModel"
