# SPDX-License-Identifier: AGPL-3.0-or-later
"""Embeddings, images, transcription and speech are recorded against the
user they are made for, as a chat's tokens are: a call with a
``requester_id`` (an agent's tool call has one filled in) records its
tokens, if it reports any, and one request against the instance and that
user. Before, these abilities took no requester and recorded nothing, so a
user's calls cost nobody."""

from __future__ import annotations

import base64
import json
import uuid
from typing import Any, List

import pytest

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.ai.EXT_AI import EXT_AI
from zephyrex.extensions.ai.PRV_OpenAI import PRV_OpenAI_AI
from zephyrex.extensions.ai_agents.AbilityInvoker import ability_to_tool_schema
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
EMBEDDINGS = {
    "model": "text-embedding-3-small",
    "data": [{"index": 0, "embedding": [0.1, 0.2]}],
    "usage": {"prompt_tokens": 4, "total_tokens": 4},
}
AUDIO = base64.b64encode(b"ID3 fake audio").decode()


def usage_rows(registry: Any, instance: Any) -> List[Any]:
    rows = ProviderInstanceUsageManager(
        model_registry=registry, requester_id=env("ROOT_ID")
    ).list(provider_instance_id=instance.id)
    return sorted((r.key, r.value, r.user_id) for r in rows)


class TestAttribution(ExtensionServerMixin):
    extension_class = EXT_AI

    @pytest.fixture
    def openai(self, server, local_http_server, monkeypatch):
        """A root OpenAI instance in this server's own app (the app EXT_AI's
        root resolves against), alone in the root rotation."""
        registry = server.app.state.model_registry
        root = env("ROOT_ID")
        http = local_http_server(
            {
                "/v1/embeddings": (200, JSON, json.dumps(EMBEDDINGS).encode()),
                "/v1/images/generations": (
                    200,
                    JSON,
                    json.dumps({"data": [{"b64_json": "aW1n"}]}).encode(),
                ),
                "/v1/audio/transcriptions": (
                    200,
                    JSON,
                    json.dumps({"text": "hello"}).encode(),
                ),
                "/v1/audio/speech": (200, {"Content-Type": "audio/mpeg"}, b"mp3"),
            }
        )
        provider_id = (
            ProviderManager(model_registry=registry, requester_id=root)
            .get(name=PRV_OpenAI_AI.name)
            .id
        )
        instance = ProviderInstanceManager(
            model_registry=registry, requester_id=root
        ).create(
            name=f"attribution_{uuid.uuid4().hex[:8]}",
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
            name=f"attribution_rotation_{uuid.uuid4().hex[:8]}", description="d"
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
        return registry, instance

    async def test_an_embedding_is_recorded_against_its_user(self, openai, admin_a):
        registry, instance = openai
        found = await EXT_AI.embed(["a"], requester_id=admin_a.id)
        assert found["embeddings"] == [[0.1, 0.2]]
        assert found["usage"] == {"input_tokens": 4, "output_tokens": 0}
        assert usage_rows(registry, instance) == [
            ("input_tokens", 4, admin_a.id),
            ("requests", 1, admin_a.id),
        ]

    @pytest.mark.parametrize(
        "call",
        [
            lambda user: EXT_AI.generate_image("a red cube", requester_id=user),
            lambda user: EXT_AI.transcribe(AUDIO, requester_id=user),
            lambda user: EXT_AI.speak("hello", requester_id=user),
        ],
        ids=["image", "transcription", "speech"],
    )
    async def test_a_call_without_tokens_is_one_request_for_its_user(
        self, openai, admin_a, call
    ):
        registry, instance = openai
        await call(admin_a.id)
        assert usage_rows(registry, instance) == [("requests", 1, admin_a.id)]

    async def test_an_embedding_names_whom_it_is_for(self, openai):
        """An embedding made for nobody was recorded against nobody, on the
        server's own instance: the requester is no longer optional."""
        registry, instance = openai
        with pytest.raises(TypeError):
            await EXT_AI.embed(["a"])
        assert usage_rows(registry, instance) == []

    async def test_as_user_runs_only_on_that_users_instances(self, openai, admin_a):
        """``as_user`` chooses the instances, as for chat: here the chain is
        the operator's system instances, so the root instance is refused and
        nothing is recorded."""
        from fastapi import HTTPException

        registry, instance = openai
        with pytest.raises(HTTPException):
            await EXT_AI.transcribe(AUDIO, as_user=admin_a.id, requester_id=admin_a.id)
        assert usage_rows(registry, instance) == []

    @pytest.mark.parametrize(
        "name",
        ["embed", "generate_image", "transcribe", "transcribe_timed", "speak"],
    )
    def test_an_agent_never_names_whose_call_it_is(self, name):
        """requester_id is the invoker's to fill; as_user and instance_ids
        are server-only."""
        schema = ability_to_tool_schema(name, getattr(EXT_AI, name))
        properties = schema["function"]["parameters"]["properties"]
        assert not {"requester_id", "as_user", "instance_ids"} & set(properties)
