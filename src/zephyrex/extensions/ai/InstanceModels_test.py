# SPDX-License-Identifier: AGPL-3.0-or-later
"""``list_instance_models``: the models one instance's server offers (its
``GET {base}/models``), read in each API's own shape, for an instance the
caller may use."""

from __future__ import annotations

import json
from typing import Any

import pytest
from fastapi import HTTPException

from zephyrex.extensions.ai.EXT_AI import EXT_AI, model_ids
from zephyrex.extensions.ai.PRV_Anthropic import PRV_Anthropic_AI
from zephyrex.extensions.ai.PRV_OpenAICompatible import PRV_OpenAICompatible_AI

JSON = {"Content-Type": "application/json"}
OPENAI_MODELS = {"object": "list", "data": [{"id": "qwen"}, {"id": "llama"}, {}]}
ANTHROPIC_MODELS = {"data": [{"id": "claude-x", "type": "model"}, {"type": "model"}]}


@pytest.mark.parametrize(
    ("answer", "ids"),
    [
        (OPENAI_MODELS, ["qwen", "llama"]),
        ({"data": [{"id": "models/gemini-x"}]}, ["gemini-x"]),
        ({"error": "no"}, None),
        ([1, 2], None),
    ],
)
def test_model_ids(answer: Any, ids: Any):
    assert model_ids(answer) == ids


class TestListing:
    @pytest.fixture
    def server(self, local_http_server):
        return local_http_server(
            {
                "/v1/models": (200, JSON, json.dumps(OPENAI_MODELS).encode()),
                "/anthropic/models": (200, JSON, json.dumps(ANTHROPIC_MODELS).encode()),
            }
        )

    async def test_an_openai_compatible_server(
        self, server, provider_instance, rotation_over, monkeypatch
    ):
        instance = provider_instance(
            PRV_OpenAICompatible_AI,
            api_key="k",
            model_name="qwen",
            settings={"base_url": f"{server.base_url}/v1"},
        )
        monkeypatch.setattr(EXT_AI, "_root_rotation_cache", rotation_over(instance))
        assert await EXT_AI.list_instance_models(str(instance.id)) == ["qwen", "llama"]
        request = server.requests[0]
        assert (request.method, request.path) == ("GET", "/v1/models")
        assert request.headers["authorization"] == "Bearer k"

    async def test_anthropic_in_its_own_shape(
        self, server, provider_instance, rotation_over, monkeypatch
    ):
        instance = provider_instance(
            PRV_Anthropic_AI,
            api_key="k",
            settings={"base_url": f"{server.base_url}/anthropic"},
        )
        monkeypatch.setattr(EXT_AI, "_root_rotation_cache", rotation_over(instance))
        assert await EXT_AI.list_instance_models(str(instance.id)) == ["claude-x"]
        assert server.requests[0].headers["x-api-key"] == "k"
        assert server.requests[0].headers["anthropic-version"]

    async def test_an_unknown_instance_is_not_found(
        self, server, provider_instance, rotation_over, monkeypatch
    ):
        instance = provider_instance(
            PRV_OpenAICompatible_AI, settings={"base_url": f"{server.base_url}/v1"}
        )
        monkeypatch.setattr(EXT_AI, "_root_rotation_cache", rotation_over(instance))
        with pytest.raises(HTTPException) as raised:
            await EXT_AI.list_instance_models("no-such-instance")
        assert raised.value.status_code == 404
        assert server.requests == []
