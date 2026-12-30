# SPDX-License-Identifier: AGPL-3.0-or-later
"""A person's export holds what they put in conversations, and nothing other
people wrote there."""

import json
from typing import Any, Set

from zephyrex.extensions.conversations.BLL_Conversations import (
    ArtifactManager,
    ConversationManager,
)
from zephyrex.extensions.conversations.BLL_PersonalData import export_conversations
from zephyrex.extensions.conversations.Conversations_access_test import (
    AcquaintedServer,
)
from zephyrex.extensions.privacy.Export import portable, registered_exporters


class TestExportedConversations(AcquaintedServer):
    def _said(self, user: Any, registry: Any) -> Set[str]:
        return {m.content for m in export_conversations(user.id, registry)["messages"]}

    def test_each_gets_their_own_words(self, server, admin_a, user_b):
        registry = server.app.state.model_registry
        hers = ConversationManager(requester_id=admin_a.id, model_registry=registry)
        his = ConversationManager(requester_id=user_b.id, model_registry=registry)
        chat = hers.create(name="Tea", is_group_chat=True)
        hers.add_participant(chat.id, user_b.id)
        hers.messages.create(conversation_id=chat.id, content="Tea?")
        his.messages.create(conversation_id=chat.id, content="Coffee.")
        hers.messages.create_agent_message(conversation_id=chat.id, content="Water!")
        gone = hers.messages.create(conversation_id=chat.id, content="Never mind")
        hers.messages.delete(gone.id)
        ArtifactManager(requester_id=user_b.id, model_registry=registry).create(
            conversation_id=chat.id,
            name="beans.txt",
            relative_path="beans.txt",
            hosted_path="/files/beans.txt",
            content="arabica",
        )

        said = self._said(admin_a, registry)
        assert {"Tea?", "Water!"} <= said
        assert not {"Coffee.", "Never mind"} & said
        said = self._said(user_b, registry)
        assert "Coffee." in said and not {"Tea?", "Water!"} & said

        found = export_conversations(user_b.id, registry)
        assert chat.id not in {c.id for c in found["conversations"]}
        assert chat.id in {m.conversation_id for m in found["memberships"]}
        assert "arabica" in {v.content for v in found["file_versions"]}
        theirs = export_conversations(admin_a.id, registry)
        assert chat.id in {c.id for c in theirs["conversations"]}
        assert "arabica" not in json.dumps(portable(theirs, frozenset()))

    def test_it_is_registered(self, server):
        assert registered_exporters()["conversations"] is export_conversations
