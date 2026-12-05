# SPDX-License-Identifier: AGPL-3.0-or-later
"""Token counts from a model server's own tokenizer, held to the contract
cases (Tokenize_cases.json, a copy of zephyrex-rpg's
contract/tokenize-cases.json), and ``EXT_AI.count_tokens`` over a local
stand-in: llama.cpp, vLLM or KoboldCpp, else None."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict

import pytest

from zephyrex.extensions.ai.EXT_AI import EXT_AI
from zephyrex.extensions.ai.PRV_Anthropic import PRV_Anthropic_AI
from zephyrex.extensions.ai.PRV_OpenAICompatible import PRV_OpenAICompatible_AI
from zephyrex.extensions.ai.Tokenize import (
    token_count_from,
    tokenize_requests,
    tokenizer_root,
)

CASES = json.loads((Path(__file__).parent / "Tokenize_cases.json").read_text())
JSON = {"Content-Type": "application/json"}


@pytest.mark.parametrize("case", CASES["roots"], ids=lambda c: c["name"])
def test_root_case(case: Dict[str, Any]):
    assert tokenizer_root(case["base_url"]) == case["root"]


@pytest.mark.parametrize("case", CASES["requests"], ids=lambda c: c["name"])
def test_request_case(case: Dict[str, Any]):
    assert (
        tokenize_requests(case["base_url"], case["model"], case["text"])
        == case["tries"]
    )


@pytest.mark.parametrize("case", CASES["answers"], ids=lambda c: c["name"])
def test_answer_case(case: Dict[str, Any]):
    assert token_count_from(case["answer"]) == case["count"]


def vllm(request: Any) -> Any:
    """vLLM's /tokenize: it refuses llama.cpp's body and counts its own."""
    body = json.loads(request.body)
    if "content" in body:
        return 400, JSON, b'{"error": "prompt is required"}'
    return 200, JSON, json.dumps({"count": 7, "tokens": [1]}).encode()


class TestCounting:
    @pytest.fixture
    def server(self, local_http_server):
        return local_http_server(
            {
                "/llama/tokenize": (200, JSON, b'{"tokens": [1, 2, 3]}'),
                "/vllm/tokenize": vllm,
                "/kobold/api/extra/tokencount": (200, JSON, b'{"value": 5}'),
            }
        )

    def instance(self, provider_instance, server, path):
        return provider_instance(
            PRV_OpenAICompatible_AI,
            model_name="qwen",
            settings={"base_url": f"{server.base_url}/{path}/v1"},
        )

    @pytest.mark.parametrize(
        ("path", "count"), [("llama", 3), ("vllm", 7), ("kobold", 5), ("none", None)]
    )
    async def test_each_server_answers_its_own_way(
        self, server, provider_instance, path, count
    ):
        instance = self.instance(provider_instance, server, path)
        assert await PRV_OpenAICompatible_AI.count_tokens(instance, "Hello") == count

    async def test_the_vllm_body_names_the_model(self, server, provider_instance):
        instance = self.instance(provider_instance, server, "vllm")
        await PRV_OpenAICompatible_AI.count_tokens(instance, "Hello")
        assert json.loads(server.requests[-1].body) == {
            "model": "qwen",
            "prompt": "Hello",
        }

    async def test_the_ability_counts_on_the_named_instance(
        self, server, provider_instance, rotation_over, monkeypatch
    ):
        llama = self.instance(provider_instance, server, "llama")
        kobold = self.instance(provider_instance, server, "kobold")
        monkeypatch.setattr(
            EXT_AI, "_root_rotation_cache", rotation_over(llama, kobold)
        )
        assert await EXT_AI.count_tokens("Hello") == 3
        assert await EXT_AI.count_tokens("Hello", instance_ids=[str(kobold.id)]) == 5

    async def test_with_no_server_that_counts_it_is_none(
        self, server, provider_instance, rotation_over, monkeypatch
    ):
        chat_only = provider_instance(
            PRV_Anthropic_AI, api_key="k", settings={"base_url": server.base_url}
        )
        monkeypatch.setattr(EXT_AI, "_root_rotation_cache", rotation_over(chat_only))
        assert await EXT_AI.count_tokens("Hello") is None
        assert server.requests == []
