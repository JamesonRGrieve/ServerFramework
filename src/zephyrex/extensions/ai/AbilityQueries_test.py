# SPDX-License-Identifier: AGPL-3.0-or-later
"""Every AI ability does the same database work however many provider
instances the database holds: an instance is mostly somebody's own, so a
call that read them all grew with every user who added one. Measured on the
root rotation, and on named instances for a user (``as_user`` with
``instance_ids``)."""

from __future__ import annotations

import base64
import json
import uuid
from typing import Any, Dict, List

import pytest

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.ai.EXT_AI import EXT_AI
from zephyrex.extensions.ai.PRV_OpenAI import PRV_OpenAI_AI
from zephyrex.extensions.ai.PRV_OpenAICompatible import PRV_OpenAICompatible_AI
from zephyrex.lib.Environment import env
from zephyrex.logic.BLL_Providers import (
    ProviderInstanceManager,
    ProviderInstanceSettingManager,
    ProviderManager,
    RotationManager,
    RotationProviderInstanceManager,
)
from zephyrex.testing.AbilityProbes import AbilityProbe, assert_abilities_flat

HI = [{"role": "user", "content": "Hi"}]
AUDIO = base64.b64encode(b"ID3 fake audio").decode()
QUESTIONS = {"fight": {"type": "noul", "instructions": "Fight?"}}
USAGE = {"prompt_tokens": 4, "completion_tokens": 2}


def answer(body: Any) -> Any:
    return 200, {"Content-Type": "application/json"}, json.dumps(body).encode()


def completion(whole: Dict[str, Any], delta: Dict[str, Any]) -> Any:
    """A route answering ``whole``, or ``delta`` as a stream when asked to."""

    def route(request: Any) -> Any:
        if not json.loads(request.body).get("stream"):
            return answer({"model": "m", "choices": [whole], "usage": USAGE})
        events = [
            json.dumps({"model": "m", "choices": [delta]}),
            json.dumps({"choices": [{"finish_reason": "stop"}], "usage": USAGE}),
            "[DONE]",
        ]
        body = "".join(f"data: {event}\n\n" for event in events).encode()
        return 200, {"Content-Type": "text/event-stream"}, body

    return route


ROUTES = {
    "/v1/chat/completions": completion(
        {"message": {"content": "{}"}, "finish_reason": "stop"},
        {"delta": {"content": "Hello."}},
    ),
    "/v1/completions": completion(
        {"text": "Hello.", "finish_reason": "stop"}, {"text": "Hello."}
    ),
    "/v1/embeddings": answer(
        {"model": "m", "data": [{"index": 0, "embedding": [0.1]}], "usage": USAGE}
    ),
    "/v1/images/generations": answer({"data": [{"b64_json": "aW1n"}]}),
    "/v1/audio/transcriptions": answer(
        {"text": "Hi.", "segments": [{"start": 0.0, "end": 1.0, "text": "Hi."}]}
    ),
    "/v1/audio/speech": (200, {"Content-Type": "audio/mpeg"}, b"mp3"),
}


async def read(stream: Any) -> List[Any]:
    return [event async for event in stream]


def probes(**who: Any) -> Dict[str, AbilityProbe]:
    """Each ability called for ``who`` (``requester_id`` and the rest)."""
    ai = EXT_AI
    return {
        "ai.chat": lambda: ai.chat(HI, **who),
        "ai.chat_stream": lambda: read(ai.chat_stream(HI, **who)),
        "ai.complete_text": lambda: ai.complete_text("Once", **who),
        "ai.complete_text_stream": lambda: read(ai.complete_text_stream("Once", **who)),
        "ai.decide": lambda: ai.decide("A tea party.", QUESTIONS, **who),
        "ai.generate_text": lambda: ai.generate_text("Hi", **who),
        "ai.embed": lambda: ai.embed(["a"], **who),
        "ai.generate_image": lambda: ai.generate_image("a red cube", **who),
        "ai.transcribe": lambda: ai.transcribe(AUDIO, **who),
        "ai.transcribe_timed": lambda: ai.transcribe_timed(AUDIO, **who),
        "ai.speak": lambda: ai.speak("hello", **who),
    }


class TestQueriesStayFlat(ExtensionServerMixin):
    extension_class = EXT_AI

    @pytest.fixture
    def instances(self, server, local_http_server, monkeypatch):
        """The ids of two system instances that between them offer every
        ability, alone in the root rotation."""
        registry = server.app.state.model_registry
        as_root = {"model_registry": registry, "requester_id": env("ROOT_ID")}
        http = local_http_server(ROUTES)
        rotation = RotationManager(**as_root).create(
            name=f"queries_{uuid.uuid4().hex[:8]}", description="d"
        )
        made: List[str] = []
        parent = None
        for provider in (PRV_OpenAI_AI, PRV_OpenAICompatible_AI):
            instance = ProviderInstanceManager(**as_root).create(
                name=f"queries_{uuid.uuid4().hex[:8]}",
                provider_id=ProviderManager(**as_root).get(name=provider.name).id,
                api_key="sk-test",
                model_name="m",
                scope="system",
            )
            ProviderInstanceSettingManager(**as_root).create(
                provider_instance_id=instance.id,
                key="base_url",
                value=f"{http.base_url}/v1",
            )
            parent = (
                RotationProviderInstanceManager(**as_root)
                .create(
                    rotation_id=rotation.id,
                    provider_instance_id=instance.id,
                    parent_id=parent,
                )
                .id
            )
            made.append(str(instance.id))
        root = RotationManager(**as_root, target_id=rotation.id)
        monkeypatch.setattr(EXT_AI, "_root_rotation_cache", root)
        return made

    async def flat(self, server: Any, abilities: Dict[str, AbilityProbe]) -> None:
        database = server.app.state.model_registry.database_manager
        tables = database.Base.metadata.tables
        await assert_abilities_flat(
            abilities,
            database.engine,
            [
                tables["provider_instances"],
                tables["provider_instance_settings"],
                tables["provider_instance_usages"],
            ],
        )

    async def test_on_the_root_rotation(self, server, instances, admin_a):
        await self.flat(server, probes(requester_id=admin_a.id))

    async def test_for_a_user_on_named_instances(self, server, instances, admin_a):
        """Each ability runs on the one instance named that offers it."""
        openai, compatible = instances
        who = {"requester_id": admin_a.id, "as_user": admin_a.id}
        text = {"ai.complete_text", "ai.complete_text_stream"}
        on_openai = probes(**who, instance_ids=[openai])
        on_compatible = probes(**who, instance_ids=[compatible])
        await self.flat(
            server,
            {
                name: (on_compatible if name in text else on_openai)[name]
                for name in on_openai
            },
        )
