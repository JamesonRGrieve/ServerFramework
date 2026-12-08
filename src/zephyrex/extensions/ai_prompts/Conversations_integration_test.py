# SPDX-License-Identifier: AGPL-3.0-or-later
"""ai_prompts with conversations loaded: a message records its prompt.

conversations is an optional dependency of ai_prompts. When both are
loaded, ai_prompts extends conversations' messages with ``prompt_id``
(BLL_AI_Prompts, migration 003). No test ever drove that path: the
ai_prompts test servers booted conversations only alongside, and nothing
posted or read a message there. This class boots the pair and drives it
over the API: a message is posted with the prompt it came from, and both
the listing and the read return the prompt with it."""

from typing import Any, Dict

import pytest

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.ai_prompts.EXT_AI_Prompts import EXT_AI_Prompts


def auth(user: Any) -> Dict[str, str]:
    return {"Authorization": f"Bearer {user.jwt}"}


class TestMessagesRecordTheirPrompt(ExtensionServerMixin):
    extension_class = EXT_AI_Prompts
    with_optional_extensions = ("conversations",)

    @pytest.fixture(scope="class")
    def prompt(self, server, admin_a) -> Dict[str, Any]:
        response = server.post(
            "/v1/prompt",
            json={"prompt": {"name": "Summarise", "content": "Summarise {TEXT}"}},
            headers=auth(admin_a),
        )
        assert response.status_code == 201, response.text
        created: Dict[str, Any] = response.json()["prompt"]
        return created

    @pytest.fixture(scope="class")
    def conversation(self, server, admin_a) -> Dict[str, Any]:
        response = server.post(
            "/v1/conversation",
            json={"conversation": {"name": "Notes", "is_group_chat": True}},
            headers=auth(admin_a),
        )
        assert response.status_code == 201, response.text
        created: Dict[str, Any] = response.json()["conversation"]
        return created

    def _post(self, server, user, conversation_id, **extra) -> Dict[str, Any]:
        response = server.post(
            "/v1/message",
            json={
                "message": {
                    "conversation_id": conversation_id,
                    "content": "The summary",
                    **extra,
                }
            },
            headers=auth(user),
        )
        assert response.status_code == 201, response.text
        posted: Dict[str, Any] = response.json()["message"]
        return posted

    def test_a_message_records_the_prompt_it_came_from(
        self, server, admin_a, prompt, conversation
    ):
        posted = self._post(server, admin_a, conversation["id"], prompt_id=prompt["id"])
        assert posted["prompt_id"] == prompt["id"]

        read = server.get(f"/v1/message/{posted['id']}", headers=auth(admin_a))
        assert read.status_code == 200, read.text
        assert read.json()["message"]["prompt_id"] == prompt["id"]

        listed = server.get(
            "/v1/message",
            params={"conversation_id": conversation["id"]},
            headers=auth(admin_a),
        )
        assert listed.status_code == 200, listed.text
        found = [m for m in listed.json()["messages"] if m["id"] == posted["id"]]
        assert [m["prompt_id"] for m in found] == [prompt["id"]]

    def test_a_message_without_a_prompt_has_none(self, server, admin_a, conversation):
        posted = self._post(server, admin_a, conversation["id"])
        assert posted["prompt_id"] is None
        read = server.get(f"/v1/message/{posted['id']}", headers=auth(admin_a))
        assert read.status_code == 200, read.text
        assert read.json()["message"]["prompt_id"] is None
