# SPDX-License-Identifier: AGPL-3.0-or-later
"""Both ways a chat reaches a model record its usage against its user.

A chain step calls ``EXT_AI.chat`` (the root rotation, or the user's own
instances); an agent's turn drives a rotation over
``EXT_AI.provider_call(CHAT)`` (its pinned instances, or its rotation). Any
usage or limit accounting must see both, so each is held here to the same
record: the chat's input and output tokens, against the user it was for.
(A chat records its tokens only; the one ``requests`` row is the other
abilities' record, written by ``served``.)"""

from __future__ import annotations

import json
import uuid
from typing import Any, List

import pytest

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.ai.EXT_AI import CHAT, EXT_AI
from zephyrex.extensions.ai.PRV_OpenAI import PRV_OpenAI_AI
from zephyrex.lib.Environment import env
from zephyrex.logic.BLL_Providers import (
    ProviderInstanceManager,
    ProviderInstanceSettingManager,
    ProviderInstanceUsageManager,
    ProviderManager,
    RotationManager,
    RotationProviderInstanceManager,
)

JSON = {"Content-Type": "application/json"}
CHAT_ANSWER = {
    "model": "gpt-test",
    "choices": [
        {"message": {"role": "assistant", "content": "hi"}, "finish_reason": "stop"}
    ],
    "usage": {"prompt_tokens": 3, "completion_tokens": 2},
}
MESSAGES = [{"role": "user", "content": "hello"}]


def usage_rows(registry: Any, instance: Any) -> List[Any]:
    rows = ProviderInstanceUsageManager(
        model_registry=registry, requester_id=env("ROOT_ID")
    ).list(provider_instance_id=instance.id)
    return sorted((r.key, r.value, r.user_id) for r in rows)


class TestChatRoutesRecordUsage(ExtensionServerMixin):
    extension_class = EXT_AI

    @pytest.fixture
    def openai(self, server, local_http_server, monkeypatch):
        """A root OpenAI chat instance alone in its own rotation, which is
        also EXT_AI's root rotation for the test."""
        registry = server.app.state.model_registry
        root = env("ROOT_ID")
        http = local_http_server(
            {"/v1/chat/completions": (200, JSON, json.dumps(CHAT_ANSWER).encode())}
        )
        provider_id = (
            ProviderManager(model_registry=registry, requester_id=root)
            .get(name=PRV_OpenAI_AI.name)
            .id
        )
        instance = ProviderInstanceManager(
            model_registry=registry, requester_id=root
        ).create(
            name=f"routes_{uuid.uuid4().hex[:8]}",
            provider_id=provider_id,
            api_key="sk-test",
            scope="root",
        )
        ProviderInstanceSettingManager(
            model_registry=registry, requester_id=root
        ).create(
            provider_instance_id=instance.id,
            key="base_url",
            value=f"{http.base_url}/v1",
        )
        rotation = RotationManager(model_registry=registry, requester_id=root).create(
            name=f"routes_rotation_{uuid.uuid4().hex[:8]}", description="d"
        )
        RotationProviderInstanceManager(
            model_registry=registry, requester_id=root
        ).create(rotation_id=rotation.id, provider_instance_id=instance.id)
        monkeypatch.setattr(
            EXT_AI,
            "_root_rotation_cache",
            RotationManager(
                model_registry=registry, requester_id=root, target_id=rotation.id
            ),
        )
        return registry, instance, rotation

    def expected(self, user_id: str) -> List[Any]:
        return [("input_tokens", 3, user_id), ("output_tokens", 2, user_id)]

    async def test_a_chain_steps_chat_is_recorded(self, openai, admin_a):
        registry, instance, _ = openai
        await EXT_AI.chat(MESSAGES, requester_id=admin_a.id)
        assert usage_rows(registry, instance) == self.expected(admin_a.id)

    async def test_an_agent_turns_chat_is_recorded(self, openai, admin_a):
        registry, instance, rotation = openai
        turn_rotation = RotationManager(
            model_registry=registry, requester_id=env("ROOT_ID"), target_id=rotation.id
        )
        await turn_rotation.arotate(
            EXT_AI.provider_call(CHAT),
            MESSAGES,
            None,
            requester_id=admin_a.id,
            ability=CHAT,
        )
        assert usage_rows(registry, instance) == self.expected(admin_a.id)
