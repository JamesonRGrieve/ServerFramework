# SPDX-License-Identifier: AGPL-3.0-or-later
"""The Bifrost gateway: transcription through its OpenAI-compatible
``/audio/transcriptions`` (Speaches faster-whisper behind it), the
operator's instance configured from the environment alone, and that
instance reaching a gateway on the private network with no
EGRESS_ALLOWED_HOSTS line, while a user's instance is still refused there
(Practice Interview, 2026-12-23)."""

import json

import pytest

from zephyrex.extensions.ai.EXT_AI import TIMED_TRANSCRIPTION, TRANSCRIPTION
from zephyrex.extensions.ai.PRV_Bifrost import PRV_Bifrost_AI
from zephyrex.extensions.ExternalErrors import (
    InvalidInputExternalError,
    NotConfiguredExternalError,
)

JSON = {"Content-Type": "application/json"}
HELLO = [{"role": "user", "content": "Say hello."}]
CHAT_REPLY = json.dumps(
    {
        "model": "24gb/qwen3.5-9b:q8",
        "choices": [
            {
                "finish_reason": "stop",
                "message": {"role": "assistant", "content": "Hello."},
            }
        ],
        "usage": {"prompt_tokens": 9, "completion_tokens": 2},
    }
).encode()
WHISPER = "speaches/Systran/faster-whisper-small"
TRANSCRIPT = json.dumps({"text": "I led the migration."}).encode()
TIMED = json.dumps(
    {
        "text": "I led the migration.",
        "segments": [{"start": 0.0, "end": 1.5, "text": "I led the migration."}],
    }
).encode()


@pytest.fixture(autouse=True)
def _guarded(monkeypatch):
    """The SSRF guard on, with no egress allowance but what a test grants."""
    monkeypatch.delenv("DISABLE_SSRF_GUARD", raising=False)
    monkeypatch.delenv("EGRESS_ALLOWED_HOSTS", raising=False)
    for name in list(PRV_Bifrost_AI._env):
        monkeypatch.delenv(name, raising=False)


def test_bifrost_offers_transcription():
    assert {TRANSCRIPTION, TIMED_TRANSCRIPTION} <= PRV_Bifrost_AI._abilities


def test_the_new_variables_never_make_bifrost_unconfigured(monkeypatch):
    monkeypatch.setenv("BIFROST_API_URI", "http://gateway.test/v1")
    monkeypatch.setenv("BIFROST_API_KEY", "vk")
    assert PRV_Bifrost_AI.is_configured()


async def test_a_transcription_names_its_model(local_http_server, provider_instance):
    server = local_http_server({"/v1/audio/transcriptions": (200, JSON, TRANSCRIPT)})
    instance = provider_instance(
        PRV_Bifrost_AI,
        settings={
            "base_url": f"{server.base_url}/v1",
            "transcription_model": WHISPER,
        },
    )
    found = await PRV_Bifrost_AI.transcribe(instance, b"RIFFwav", "answer.wav", "en")
    assert found == {"text": "I led the migration.", "model": WHISPER}
    sent = server.requests[0].body
    assert WHISPER.encode() in sent and b"RIFFwav" in sent


async def test_a_timed_transcription_falls_back_to_the_transcription_model(
    local_http_server, provider_instance
):
    server = local_http_server({"/v1/audio/transcriptions": (200, JSON, TIMED)})
    instance = provider_instance(
        PRV_Bifrost_AI,
        settings={
            "base_url": f"{server.base_url}/v1",
            "transcription_model": WHISPER,
        },
    )
    found = await PRV_Bifrost_AI.transcribe_timed(
        instance, b"RIFFwav", "answer.wav", None
    )
    assert found["model"] == WHISPER
    assert found["segments"] == [
        {"start": 0.0, "end": 1.5, "text": "I led the migration."}
    ]
    assert b"verbose_json" in server.requests[0].body


@pytest.mark.parametrize("method", ["transcribe", "transcribe_timed"])
async def test_no_transcription_model_is_not_configured(
    method, local_http_server, provider_instance
):
    server = local_http_server({"/v1/audio/transcriptions": (200, JSON, TRANSCRIPT)})
    instance = provider_instance(
        PRV_Bifrost_AI, settings={"base_url": f"{server.base_url}/v1"}
    )
    with pytest.raises(NotConfiguredExternalError, match="transcription_model"):
        await getattr(PRV_Bifrost_AI, method)(instance, b"RIFFwav", "a.wav", None)
    assert server.requests == []


async def test_the_operator_instance_is_configured_from_the_environment(
    local_http_server, provider_instance, monkeypatch
):
    server = local_http_server({"/v1/chat/completions": (200, JSON, CHAT_REPLY)})
    monkeypatch.setenv("BIFROST_API_URI", f"{server.base_url}/v1")
    monkeypatch.setenv("BIFROST_API_KEY", "vk-operator")
    monkeypatch.setenv("BIFROST_MODEL", "24gb/qwen3.5-9b:q8")
    monkeypatch.setenv("BIFROST_EXTRA_BODY", '{"reasoning_effort": "none"}')
    instance = provider_instance(PRV_Bifrost_AI)
    await PRV_Bifrost_AI.chat(instance, HELLO)
    sent = json.loads(server.requests[0].body)
    assert sent["model"] == "24gb/qwen3.5-9b:q8"
    assert sent["reasoning_effort"] == "none"
    assert server.requests[0].headers["authorization"] == "Bearer vk-operator"


async def test_a_users_instance_takes_nothing_from_the_environment(
    local_http_server, provider_instance, monkeypatch
):
    server = local_http_server({"/v1/chat/completions": (200, JSON, CHAT_REPLY)})
    monkeypatch.setenv("BIFROST_MODEL", "24gb/qwen3.5-9b:q8")
    instance = provider_instance(
        PRV_Bifrost_AI, settings={"base_url": f"{server.base_url}/v1"}
    ).model_copy(update={"scope": "user"})
    assert PRV_Bifrost_AI.model(instance) == ""


async def test_the_operator_instance_reaches_a_private_gateway(
    local_http_server, provider_instance
):
    server = local_http_server(
        {"/v1/chat/completions": (200, JSON, CHAT_REPLY)}, allow=False
    )
    instance = provider_instance(
        PRV_Bifrost_AI,
        model_name="24gb/qwen3.5-9b:q8",
        settings={"base_url": f"{server.base_url}/v1"},
    )
    await PRV_Bifrost_AI.chat(instance, HELLO)
    assert len(server.requests) == 1


async def test_the_operator_instance_streams_from_a_private_gateway(
    local_http_server, provider_instance
):
    chunk = {"choices": [{"delta": {"content": "Hello."}, "finish_reason": None}]}
    stream = f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n".encode()
    server = local_http_server(
        {
            "/v1/chat/completions": (
                200,
                {"Content-Type": "text/event-stream"},
                stream,
            )
        },
        allow=False,
    )
    instance = provider_instance(
        PRV_Bifrost_AI,
        model_name="24gb/qwen3.5-9b:q8",
        settings={"base_url": f"{server.base_url}/v1"},
    )
    chunks = [
        data
        async for data in PRV_Bifrost_AI.stream_call(
            instance, "/chat/completions", {"model": "m", "messages": HELLO}
        )
    ]
    assert chunks[0].startswith("{") and chunks[-1] == "[DONE]"


async def test_a_users_instance_is_still_refused_a_private_gateway(
    local_http_server, provider_instance
):
    server = local_http_server(
        {"/v1/chat/completions": (200, JSON, CHAT_REPLY)}, allow=False
    )
    instance = provider_instance(
        PRV_Bifrost_AI,
        model_name="24gb/qwen3.5-9b:q8",
        settings={"base_url": f"{server.base_url}/v1"},
    ).model_copy(update={"scope": "user"})
    with pytest.raises(InvalidInputExternalError, match="SSRF guard"):
        await PRV_Bifrost_AI.chat(instance, HELLO)
    assert server.requests == []


async def test_the_trust_ends_with_the_call(local_http_server, provider_instance):
    from zephyrex.lib.ProviderHTTPClient import SSRFGuardError, validate_outbound_url

    server = local_http_server(
        {"/v1/chat/completions": (200, JSON, CHAT_REPLY)}, allow=False
    )
    instance = provider_instance(
        PRV_Bifrost_AI,
        model_name="24gb/qwen3.5-9b:q8",
        settings={"base_url": f"{server.base_url}/v1"},
    )
    await PRV_Bifrost_AI.chat(instance, HELLO)
    with pytest.raises(SSRFGuardError):
        validate_outbound_url(f"{server.base_url}/v1/chat/completions")
