# SPDX-License-Identifier: AGPL-3.0-or-later
"""The AI extension's abilities name the user each call is made for.

``chat``, ``chat_stream``, ``complete_text``, ``complete_text_stream``,
``decide``, ``generate_text``, ``generate_image``, ``transcribe``,
``transcribe_timed`` and ``speak`` took ``requester_id=None``, and a call
without one was recorded against nobody. The requester is now required
(keyword-only; ``embed`` made the same change), and a genuine server call
names ``SYSTEM_ID``, so it is recorded against SYSTEM: nothing is
unattributed.

Making it keyword-only moved no parameter an agent fills in: the tool
schemas are pinned here as they were."""

import inspect
from typing import Any, Dict, List, Tuple

import pytest

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.AbstractExtensionProvider import is_stream

# The modules, not their classes: a Test* name bound here would be collected
# again.
from zephyrex.extensions.ai import ChatRoutes_usage_test as chat_routes
from zephyrex.extensions.ai import EXT_AI_attribution_test as attribution
from zephyrex.extensions.ai.EXT_AI import EXT_AI
from zephyrex.extensions.ai_agents.AbilityInvoker import ability_to_tool_schema
from zephyrex.lib.Environment import env

# Each ability, the arguments it is called with here, and its tool schema's
# properties and required ones (as they were before the change).
ABILITIES: Dict[str, Tuple[Tuple[Any, ...], List[str], List[str]]] = {
    "chat": (
        ([{"role": "user", "content": "hi"}],),
        ["messages", "tools", "max_tokens", "temperature"],
        ["messages"],
    ),
    "chat_stream": (
        ([{"role": "user", "content": "hi"}],),
        ["messages", "tools", "max_tokens", "temperature"],
        ["messages"],
    ),
    "complete_text": (
        ("Once",),
        ["prompt", "max_tokens", "temperature"],
        ["prompt"],
    ),
    "complete_text_stream": (
        ("Once",),
        ["prompt", "max_tokens", "temperature"],
        ["prompt"],
    ),
    "decide": (
        ({"a": 1}, {"q": "Is a 1?"}),
        ["state", "questions", "token_budget"],
        ["state", "questions"],
    ),
    "generate_text": (
        ("Hi",),
        ["prompt", "max_tokens", "temperature"],
        ["prompt"],
    ),
    "generate_image": (("a red cube",), ["prompt", "size"], ["prompt"]),
    "transcribe": (
        (attribution.AUDIO,),
        ["audio_base64", "filename", "language"],
        ["audio_base64"],
    ),
    "transcribe_timed": (
        (attribution.AUDIO,),
        ["audio_base64", "filename", "language"],
        ["audio_base64"],
    ),
    "speak": (("hello",), ["text", "voice"], ["text"]),
}


@pytest.mark.parametrize("name", sorted(ABILITIES))
def test_the_requester_is_required_and_keyword_only(name):
    parameter = inspect.signature(getattr(EXT_AI, name)).parameters["requester_id"]
    assert parameter.kind is inspect.Parameter.KEYWORD_ONLY
    assert parameter.default is inspect.Parameter.empty


@pytest.mark.parametrize("name", sorted(ABILITIES))
async def test_a_call_without_a_requester_is_refused(name):
    method = getattr(EXT_AI, name)
    args = ABILITIES[name][0]
    with pytest.raises(TypeError, match="requester_id"):
        if is_stream(method):
            async for _ in method(*args):
                pass
        else:
            await method(*args)


@pytest.mark.parametrize("name", sorted(ABILITIES))
def test_an_agents_tool_schema_is_unchanged(name):
    _, properties, required = ABILITIES[name]
    schema = ability_to_tool_schema(name, getattr(EXT_AI, name))
    parameters = schema["function"]["parameters"]
    assert list(parameters["properties"]) == properties
    assert parameters["required"] == required


class TestServerCallsAreSystems(ExtensionServerMixin):
    extension_class = EXT_AI
    openai = chat_routes.TestChatRoutesRecordUsage.openai

    async def test_a_server_chat_is_recorded_against_system(self, openai):
        registry, instance, _ = openai
        system = env("SYSTEM_ID")
        await EXT_AI.chat(chat_routes.MESSAGES, requester_id=system)
        assert chat_routes.usage_rows(registry, instance) == [
            ("input_tokens", 3, system),
            ("output_tokens", 2, system),
        ]


class TestServerTranscriptionIsSystems(ExtensionServerMixin):
    extension_class = EXT_AI
    openai = attribution.TestAttribution.openai

    async def test_a_server_transcription_is_recorded_against_system(self, openai):
        registry, instance = openai
        system = env("SYSTEM_ID")
        await EXT_AI.transcribe(attribution.AUDIO, requester_id=system)
        assert attribution.usage_rows(registry, instance) == [("requests", 1, system)]
