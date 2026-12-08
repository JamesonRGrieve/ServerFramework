# SPDX-License-Identifier: AGPL-3.0-or-later
"""A conversation's participants are read at its own nested resource.

Regression (ext audit N1): /v1/conversation/{id}/participants served only
the custom POST (and DELETE .../{user_id}); reading who is in a
conversation meant filtering the flat /v1/conversation/user list. The
participants are now a nested resource with GET and LIST, scoped to the
conversation, and seen as the requester sees memberships."""

import uuid
from typing import Any, Dict, List, Set

import pytest

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.conversations.EXT_Conversations import EXT_Conversations
from zephyrex.lib.Environment import env
from zephyrex.testing.factories import add_user_to_team, create_team


def auth(user: Any) -> Dict[str, str]:
    return {"Authorization": f"Bearer {user.jwt}"}


def _rows(body: Any) -> List[Dict[str, Any]]:
    """The membership rows in a response, whatever its envelope key."""
    if isinstance(body, dict):
        for value in body.values():
            if isinstance(value, list) and all(isinstance(v, dict) for v in value):
                return value
            if isinstance(value, dict) and "user_id" in value:
                return [value]
    return []


class TestParticipantsNested(ExtensionServerMixin):
    extension_class = EXT_Conversations

    @pytest.fixture
    def chat(self, server, admin_a, user_b) -> str:
        team = create_team(server, admin_a.id, name=f"Nested {uuid.uuid4().hex[:8]}")
        add_user_to_team(server, user_b.id, team.id, env("USER_ROLE_ID"))
        made = server.post(
            "/v1/conversation",
            json={"conversation": {"name": "Plans", "is_group_chat": True}},
            headers=auth(admin_a),
        )
        assert made.status_code == 201, made.text
        chat_id = str(made.json()["conversation"]["id"])
        added = server.post(
            f"/v1/conversation/{chat_id}/participants",
            json={"user_id": user_b.id},
            headers=auth(admin_a),
        )
        assert added.status_code in (200, 201), added.text
        return chat_id

    def test_a_participant_lists_who_is_in_it(self, server, admin_a, user_b, chat):
        listed = server.get(
            f"/v1/conversation/{chat}/participants", headers=auth(user_b)
        )
        assert listed.status_code == 200, listed.text
        rows = _rows(listed.json())
        users: Set[str] = {str(row["user_id"]) for row in rows}
        assert users == {str(admin_a.id), str(user_b.id)}
        assert {str(row["conversation_id"]) for row in rows} == {chat}

        one = server.get(
            f"/v1/conversation/{chat}/participants/{rows[0]['id']}",
            headers=auth(user_b),
        )
        assert one.status_code == 200, one.text

    def test_only_this_conversations_participants(self, server, admin_a, chat):
        other = server.post(
            "/v1/conversation",
            json={"conversation": {"name": "Other", "is_group_chat": True}},
            headers=auth(admin_a),
        )
        assert other.status_code == 201, other.text
        other_id = other.json()["conversation"]["id"]
        listed = server.get(
            f"/v1/conversation/{other_id}/participants", headers=auth(admin_a)
        )
        assert listed.status_code == 200, listed.text
        assert {str(r["user_id"]) for r in _rows(listed.json())} == {str(admin_a.id)}

    def test_an_outsider_reads_no_one(self, server, admin_b, chat):
        listed = server.get(
            f"/v1/conversation/{chat}/participants", headers=auth(admin_b)
        )
        assert listed.status_code in (200, 404), listed.text
        if listed.status_code == 200:
            assert _rows(listed.json()) == []
