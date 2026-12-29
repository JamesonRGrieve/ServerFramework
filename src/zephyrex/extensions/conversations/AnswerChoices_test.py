# SPDX-License-Identifier: AGPL-3.0-or-later
"""Choosing the better of two answers: the conversation goes on from it, who
chose is kept, and only branches that answer the message can be named."""

from typing import Any, Dict

import pytest

from zephyrex.extensions.conversations.BLL_Conversations import ConversationManager
from zephyrex.extensions.conversations.Conversations_access_test import (
    AcquaintedServer,
    auth,
)

CHOICES = "/v1/answer-choice"


class TestAnswerChoices(AcquaintedServer):
    def _manager(self, server: Any, user: Any) -> ConversationManager:
        return ConversationManager(
            requester_id=user.id, model_registry=server.app.state.model_registry
        )

    @pytest.fixture
    def answered(self, server, admin_a, user_b) -> Dict[str, Any]:
        """admin_a's question with an answer on the first line and another
        in a branch, which the conversation is on; user_b takes part."""
        manager = self._manager(server, admin_a)
        chat = manager.create(name="Tea", is_group_chat=True)
        manager.add_participant(chat.id, user_b.id)
        messages = manager.messages
        question = messages.create(conversation_id=chat.id, content="Tea?")
        messages.create_agent_message(conversation_id=chat.id, content="No.")
        branch = manager.branches.create(
            conversation_id=chat.id, after_message_id=question.id
        )
        messages.create_agent_message(conversation_id=chat.id, content="Yes.")
        return {
            "conversation_id": chat.id,
            "message_id": question.id,
            "branch_id": None,
            "other_branch_id": branch.id,
        }

    def _choose(self, server: Any, user: Any, choice: Dict[str, Any]) -> Any:
        return server.post(CHOICES, json={"answer_choice": choice}, headers=auth(user))

    def _says(self, server: Any, user: Any, chat_id: str) -> Any:
        messages = self._manager(server, user).messages
        return [message.content for message in messages.recent(chat_id, 10)]

    def test_the_conversation_goes_on_from_the_better_one(
        self, server, admin_a, user_b, answered
    ):
        chat = answered["conversation_id"]
        assert self._says(server, admin_a, chat) == ["Tea?", "Yes."]
        made = self._choose(server, user_b, {**answered, "user_id": admin_a.id})
        assert made.status_code == 201, made.text
        # It is the chooser's, whoever the call names.
        assert made.json()["answer_choice"]["user_id"] == user_b.id
        assert self._says(server, admin_a, chat) == ["Tea?", "No."]
        changed = {
            **answered,
            "branch_id": answered["other_branch_id"],
            "other_branch_id": None,
        }
        assert self._choose(server, admin_a, changed).status_code == 201
        assert self._says(server, admin_a, chat) == ["Tea?", "Yes."]
        listed = server.get(
            CHOICES, params={"conversation_id": chat}, headers=auth(admin_a)
        )
        assert len(listed.json()["answer_choices"]) == 2

    def test_only_answers_to_the_message_are_chosen_between(
        self, server, admin_a, answered
    ):
        manager = self._manager(server, admin_a)
        chat = answered["conversation_id"]
        elsewhere = manager.branches.create(conversation_id=chat)
        other = manager.create(name="Other")
        stray = manager.messages.create(conversation_id=other.id, content="Hm")
        for wrong in (
            {"other_branch_id": None},
            {"other_branch_id": elsewhere.id},
            {"branch_id": elsewhere.id},
            {"message_id": stray.id},
        ):
            refused = self._choose(server, admin_a, {**answered, **wrong})
            assert refused.status_code == 422, refused.text
        assert manager.get(id=chat).branch_id == elsewhere.id

    def test_a_stranger_does_not_choose(self, server, admin_a, admin_b, answered):
        refused = self._choose(server, admin_b, answered)
        assert refused.status_code in (403, 404), refused.text
        chat = answered["conversation_id"]
        assert self._says(server, admin_a, chat) == ["Tea?", "Yes."]
