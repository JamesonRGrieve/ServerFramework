# SPDX-License-Identifier: AGPL-3.0-or-later
"""The OpenAI API's wire format, which many model servers share: Chat
Completions (with function tools), text Completions, embeddings, image generation, audio
transcription and speech. A provider names its address, its auth header,
the abilities it offers, and the error texts that mean a refused key on
the servers that refuse one with a 400."""

import base64
import contextlib
import json
from collections.abc import AsyncIterator, Mapping
from typing import Any, ClassVar, Optional
from urllib.parse import urlparse

from zephyrex.extensions.ai.EXT_AI import (
    AbstractAIProvider,
    arguments_text,
    chat_answer,
    completion_answer,
    model_ids,
    sse_data,
)
from zephyrex.extensions.ai.Tokenize import (
    TOKENIZE_TIMEOUT_MS,
    token_count_from,
    tokenize_requests,
)
from zephyrex.extensions.ExternalErrors import (
    AuthExternalError,
    BaseExternalError,
    InvalidInputExternalError,
    PermanentExternalError,
    TransientExternalError,
)
from zephyrex.logic.BLL_Providers import ProviderInstanceModel


def openai_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Neutral messages as Chat Completions messages."""
    found: list[dict[str, Any]] = []
    for message in messages:
        role = message["role"]
        if role == "tool":
            found.append(
                {
                    "role": "tool",
                    "tool_call_id": message["tool_call_id"],
                    "content": message.get("content") or "",
                }
            )
            continue
        entry: dict[str, Any] = {"role": role, "content": message.get("content")}
        if message.get("images"):
            entry["content"] = [
                {"type": "text", "text": message.get("content") or ""},
                *(
                    {"type": "image_url", "image_url": {"url": url}}
                    for url in message["images"]
                ),
            ]
        if message.get("tool_calls"):
            entry["tool_calls"] = [
                {
                    "id": call["id"],
                    "type": "function",
                    "function": {"name": call["name"], "arguments": call["arguments"]},
                }
                for call in message["tool_calls"]
            ]
        found.append(entry)
    return found


def openai_answer(answer: Mapping[str, Any], model: str) -> dict[str, Any]:
    """A Chat Completions response as a neutral chat answer."""
    choices = answer.get("choices") or []
    if not choices:
        raise TransientExternalError("The model answered with no choices")
    choice = choices[0]
    message = choice.get("message") or {}
    calls = [
        {
            "id": str(call.get("id", "")),
            "name": str((call.get("function") or {}).get("name", "")),
            "arguments": arguments_text((call.get("function") or {}).get("arguments")),
        }
        for call in message.get("tool_calls") or []
    ]
    usage = answer.get("usage") or {}
    return chat_answer(
        message.get("content"),
        calls,
        choice.get("finish_reason"),
        str(answer.get("model") or model),
        usage.get("prompt_tokens"),
        usage.get("completion_tokens"),
    )


def timed_transcript(answer: dict[str, Any]) -> dict[str, Any]:
    """An OpenAI ``verbose_json`` transcription as ``{text, segments}``.

    A model that ignored the request for segments (one that only answers
    ``json``) is a provider error, not an empty transcript."""
    raw = answer.get("segments")
    if not isinstance(raw, list):
        raise PermanentExternalError(
            "the transcription model returned no segments; set a timed "
            "transcription model that answers verbose_json (whisper-1)"
        )
    segments = [
        {
            "start": float(segment["start"]),
            "end": float(segment["end"]),
            "text": str(segment.get("text", "")).strip(),
        }
        for segment in raw
        if isinstance(segment, dict) and "start" in segment and "end" in segment
    ]
    return {"text": str(answer.get("text", "")).strip(), "segments": segments}


class OpenAICompatibleProvider(AbstractAIProvider):
    """A server speaking the OpenAI API at ``base(instance)``."""

    max_tokens_field: ClassVar[str] = "max_tokens"
    # The text Completions API names it max_tokens everywhere, OpenAI's too.
    text_max_tokens_field: ClassVar[str] = "max_tokens"
    # Texts in a 400's body that mean the key was refused.
    refused_key_markers: ClassVar[tuple[str, ...]] = ()
    embedding_model: ClassVar[str] = ""
    image_model: ClassVar[str] = ""
    transcription_model: ClassVar[str] = ""
    # A model that answers verbose_json with segments; "" uses transcription_model.
    timed_transcription_model: ClassVar[str] = ""
    speech_model: ClassVar[str] = ""
    default_voice: ClassVar[str] = "alloy"

    @classmethod
    def base(cls, instance: ProviderInstanceModel) -> str:
        url = str(cls.setting(instance, "base_url") or "").rstrip("/")
        if not url:
            raise TransientExternalError(
                f"{cls.friendly_name} address not configured", provider=cls.name
            )
        return url

    @classmethod
    def operator_trust(
        cls, instance: ProviderInstanceModel
    ) -> contextlib.AbstractContextManager[None]:
        """The SSRF guard lets an operator's (root or system) instance reach
        its own server, wherever that resolves (a gateway on the private
        network), as it lets the operator's OIDC issuer through; no
        ``EGRESS_ALLOWED_HOSTS`` line needed. A user's or team's instance
        gets no such trust: its address is still checked."""
        if not cls.reads_environment(instance):
            return contextlib.nullcontext()
        try:
            parsed = urlparse(cls.base(instance))
        except BaseExternalError:
            return contextlib.nullcontext()
        host = (parsed.hostname or "").lower()
        if not host:
            return contextlib.nullcontext()
        from zephyrex.lib.ProviderHTTPClient import trusted_hosts

        return trusted_hosts(f"{host}:{parsed.port}" if parsed.port else host)

    @classmethod
    def auth_headers(cls, instance: Optional[ProviderInstanceModel]) -> dict[str, str]:
        key = cls.setting(instance, "api_key")
        return {"Authorization": f"Bearer {key}"} if key else {}

    @classmethod
    def sent_headers(cls, instance: ProviderInstanceModel) -> dict[str, str]:
        """The headers of every request on ``instance``: its ``extra_headers``
        setting, then its credential (:meth:`auth_headers`)."""
        return {**cls.extra_headers(instance), **cls.auth_headers(instance)}

    @classmethod
    def required_model(cls, instance: ProviderInstanceModel) -> str:
        model = cls.model(instance)
        if not model:
            raise TransientExternalError(
                f"{cls.friendly_name} model not configured", provider=cls.name
            )
        return model

    @classmethod
    async def call(
        cls, instance: ProviderInstanceModel, path: str, **kwargs: Any
    ) -> Any:
        """POST ``path``; a refused key is an auth failure whatever status
        the server answers it with."""
        headers = {**cls.sent_headers(instance), **kwargs.pop("headers", {})}
        try:
            with cls.operator_trust(instance):
                return await cls.http().post(
                    f"{cls.base(instance)}{path}", headers=headers, **kwargs
                )
        except InvalidInputExternalError as exc:
            payload = str(exc.upstream_payload or "")
            if any(marker in payload for marker in cls.refused_key_markers):
                raise AuthExternalError(
                    f"{cls.friendly_name} refused the API key",
                    provider=cls.name,
                    upstream_status=exc.upstream_status,
                ) from exc
            raise

    @classmethod
    async def complete(
        cls,
        instance: ProviderInstanceModel,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None,
        max_tokens: int | None,
        temperature: float | None,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        model = cls.required_model(instance)
        body = cls.chat_body(
            instance, model, messages, tools, max_tokens, temperature, params
        )
        return openai_answer(
            await cls.call(instance, "/chat/completions", json=body), model
        )

    @classmethod
    async def stream_call(
        cls, instance: ProviderInstanceModel, path: str, body: dict[str, Any]
    ) -> AsyncIterator[str]:
        """POST ``path`` and yield its server-sent events' data, a refused
        key mapped to an auth failure as :meth:`call` maps it."""
        try:
            with cls.operator_trust(instance):
                async for line in cls.http().stream_lines(
                    "POST",
                    f"{cls.base(instance)}{path}",
                    json=body,
                    headers=cls.sent_headers(instance),
                ):
                    data = sse_data(line)
                    if data:
                        yield data
        except InvalidInputExternalError as exc:
            payload = str(exc.upstream_payload or "")
            if any(marker in payload for marker in cls.refused_key_markers):
                raise AuthExternalError(
                    f"{cls.friendly_name} refused the API key",
                    provider=cls.name,
                    upstream_status=exc.upstream_status,
                ) from exc
            raise

    @classmethod
    async def stream_chunks(
        cls, instance: ProviderInstanceModel, path: str, body: dict[str, Any]
    ) -> AsyncIterator[dict[str, Any]]:
        """:meth:`stream_call` with ``stream: true`` (and the usage asked for
        in the last chunk), each chunk parsed, until ``[DONE]``; a chunk
        that is not JSON is skipped."""
        body["stream"] = True
        body.setdefault("stream_options", {"include_usage": True})
        async for data in cls.stream_call(instance, path, body):
            if data == "[DONE]":
                break
            try:
                chunk = json.loads(data)
            except ValueError:
                continue
            if isinstance(chunk, dict):
                yield chunk

    @classmethod
    async def complete_stream(
        cls,
        instance: ProviderInstanceModel,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None,
        max_tokens: int | None,
        temperature: float | None,
        params: dict[str, Any] | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """Chat Completions with ``stream: true``: each chunk's content and
        reasoning (``reasoning_content``, or ``reasoning`` as some servers
        name it) as deltas; tool-call fragments assembled; then the finish
        reason and the usage the last chunk carries
        (``stream_options.include_usage``)."""
        model = cls.required_model(instance)
        body = cls.chat_body(
            instance, model, messages, tools, max_tokens, temperature, params
        )
        finish_reason: str | None = None
        usage: dict[str, Any] = {}
        answered_model = model
        calls: dict[int, dict[str, str]] = {}
        async for chunk in cls.stream_chunks(instance, "/chat/completions", body):
            answered_model = str(chunk.get("model") or answered_model)
            if chunk.get("usage"):
                usage = chunk["usage"]
            for choice in chunk.get("choices") or []:
                delta = choice.get("delta") or {}
                reasoning = delta.get("reasoning_content") or delta.get("reasoning")
                if reasoning:
                    yield {"reasoning": str(reasoning)}
                if delta.get("content"):
                    yield {"content": str(delta["content"])}
                for fragment in delta.get("tool_calls") or []:
                    call = calls.setdefault(
                        int(fragment.get("index", 0)),
                        {"id": "", "name": "", "arguments": ""},
                    )
                    function = fragment.get("function") or {}
                    call["id"] = str(fragment.get("id") or call["id"])
                    call["name"] += str(function.get("name") or "")
                    call["arguments"] += str(function.get("arguments") or "")
                if choice.get("finish_reason"):
                    finish_reason = choice["finish_reason"]
        yield {
            "finish_reason": finish_reason,
            "usage": {
                "input_tokens": usage.get("prompt_tokens"),
                "output_tokens": usage.get("completion_tokens"),
            },
            "model": answered_model,
            "tool_calls": [calls[i] for i in sorted(calls)] or None,
        }

    @classmethod
    def chat_body(
        cls,
        instance: ProviderInstanceModel,
        model: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None,
        max_tokens: int | None,
        temperature: float | None,
        params: dict[str, Any] | None,
    ) -> dict[str, Any]:
        """A chat request body: the call's own fields, then its extra ones
        (:meth:`request_params`) as the API names them. No ``max_tokens``
        sends no limit."""
        body: dict[str, Any] = {"model": model, "messages": openai_messages(messages)}
        if tools:
            body["tools"] = tools
        if max_tokens is not None:
            body[cls.max_tokens_field] = max_tokens
        if temperature is not None:
            body["temperature"] = temperature
        body.update(cls.request_params(instance, params))
        return body

    @classmethod
    async def list_models(cls, instance: ProviderInstanceModel) -> list[str]:
        """GET ``/models``: the ids of its model list."""
        with cls.operator_trust(instance):
            answer = await cls.http().get(
                f"{cls.base(instance)}/models", headers=cls.sent_headers(instance)
            )
        ids = model_ids(answer)
        if ids is None:
            raise PermanentExternalError(
                f"{cls.friendly_name} answered no model list", provider=cls.name
            )
        return ids

    @classmethod
    async def count_tokens(
        cls, instance: ProviderInstanceModel, text: str
    ) -> int | None:
        """The server's own count (:mod:`zephyrex.extensions.ai.Tokenize`):
        llama.cpp's, vLLM's or KoboldCpp's tokenize route at the server's
        root, the first that answers a count; None when none does."""
        headers = cls.sent_headers(instance)
        for request in tokenize_requests(cls.base(instance), cls.model(instance), text):
            try:
                with cls.operator_trust(instance):
                    answer = await cls.http().post(
                        request["url"],
                        json=request["body"],
                        headers=headers,
                        deadline_ms=TOKENIZE_TIMEOUT_MS,
                    )
            except BaseExternalError:
                continue
            count = token_count_from(answer)
            if count is not None:
                return count
        return None

    @classmethod
    def text_body(
        cls,
        instance: ProviderInstanceModel,
        model: str,
        prompt: str,
        max_tokens: int | None,
        temperature: float | None,
        params: dict[str, Any] | None,
    ) -> dict[str, Any]:
        """A text Completions request body, as :meth:`chat_body` builds a
        chat one."""
        body: dict[str, Any] = {"model": model, "prompt": prompt}
        if max_tokens is not None:
            body[cls.text_max_tokens_field] = max_tokens
        if temperature is not None:
            body["temperature"] = temperature
        body.update(cls.request_params(instance, params))
        return body

    @classmethod
    async def continue_text(
        cls,
        instance: ProviderInstanceModel,
        prompt: str,
        max_tokens: int | None,
        temperature: float | None,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """POST ``/completions``: the first choice's text."""
        model = cls.required_model(instance)
        answer = await cls.call(
            instance,
            "/completions",
            json=cls.text_body(
                instance, model, prompt, max_tokens, temperature, params
            ),
        )
        choices = answer.get("choices") or []
        if not choices:
            raise TransientExternalError(
                f"{cls.friendly_name} answered with no choices", provider=cls.name
            )
        usage = answer.get("usage") or {}
        return completion_answer(
            choices[0].get("text"),
            choices[0].get("finish_reason"),
            str(answer.get("model") or model),
            usage.get("prompt_tokens"),
            usage.get("completion_tokens"),
        )

    @classmethod
    async def continue_text_stream(
        cls,
        instance: ProviderInstanceModel,
        prompt: str,
        max_tokens: int | None,
        temperature: float | None,
        params: dict[str, Any] | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """``/completions`` streamed: each chunk's text as a delta, then the
        finish reason and the usage the last chunk carries."""
        model = cls.required_model(instance)
        body = cls.text_body(instance, model, prompt, max_tokens, temperature, params)
        finish_reason: str | None = None
        usage: dict[str, Any] = {}
        answered_model = model
        async for chunk in cls.stream_chunks(instance, "/completions", body):
            answered_model = str(chunk.get("model") or answered_model)
            if chunk.get("usage"):
                usage = chunk["usage"]
            for choice in chunk.get("choices") or []:
                if choice.get("text"):
                    yield {"content": str(choice["text"])}
                if choice.get("finish_reason"):
                    finish_reason = choice["finish_reason"]
        yield {
            "finish_reason": finish_reason,
            "usage": {
                "input_tokens": usage.get("prompt_tokens"),
                "output_tokens": usage.get("completion_tokens"),
            },
            "model": answered_model,
        }

    @classmethod
    async def embed(
        cls, instance: ProviderInstanceModel, texts: list[str]
    ) -> dict[str, Any]:
        model = str(cls.setting(instance, "embedding_model") or cls.embedding_model)
        answer = await cls.call(
            instance,
            "/embeddings",
            json={"model": model, "input": texts, "encoding_format": "float"},
        )
        rows = sorted(answer.get("data") or [], key=lambda row: row.get("index", 0))
        embeddings = [row["embedding"] for row in rows]
        if len(embeddings) != len(texts):
            raise TransientExternalError(
                f"{cls.friendly_name} returned {len(embeddings)} embeddings "
                f"for {len(texts)} texts",
                provider=cls.name,
            )
        tokens = (answer.get("usage") or {}).get("prompt_tokens")
        return {
            "embeddings": embeddings,
            "model": str(answer.get("model") or model),
            "dimensions": len(embeddings[0]) if embeddings else 0,
            "usage": {
                "input_tokens": tokens if isinstance(tokens, int) else None,
                "output_tokens": 0,
            },
        }

    @classmethod
    async def image(
        cls, instance: ProviderInstanceModel, prompt: str, size: str
    ) -> dict[str, Any]:
        model = str(cls.setting(instance, "image_model") or cls.image_model)
        answer = await cls.call(
            instance,
            "/images/generations",
            json={"model": model, "prompt": prompt, "size": size, "n": 1},
        )
        images = [
            {"base64": row["b64_json"]} if row.get("b64_json") else {"url": row["url"]}
            for row in answer.get("data") or []
            if row.get("b64_json") or row.get("url")
        ]
        if not images:
            raise PermanentExternalError(
                f"{cls.friendly_name} returned no image", provider=cls.name
            )
        return {"images": images, "model": model}

    @classmethod
    async def transcribe(
        cls,
        instance: ProviderInstanceModel,
        audio: bytes,
        filename: str,
        language: str | None,
    ) -> dict[str, Any]:
        model = str(
            cls.setting(instance, "transcription_model") or cls.transcription_model
        )
        form = {"model": model, "response_format": "json"}
        if language:
            form["language"] = language
        answer = await cls.call(
            instance,
            "/audio/transcriptions",
            data=form,
            files={"file": (filename, audio, "application/octet-stream")},
        )
        return {"text": str(answer.get("text", "")), "model": model}

    @classmethod
    async def transcribe_timed(
        cls,
        instance: ProviderInstanceModel,
        audio: bytes,
        filename: str,
        language: str | None,
    ) -> dict[str, Any]:
        model = str(
            cls.setting(instance, "timed_transcription_model")
            or cls.timed_transcription_model
            or cls.setting(instance, "transcription_model")
            or cls.transcription_model
        )
        form = {
            "model": model,
            "response_format": "verbose_json",
            "timestamp_granularities[]": "segment",
        }
        if language:
            form["language"] = language
        answer = await cls.call(
            instance,
            "/audio/transcriptions",
            data=form,
            files={"file": (filename, audio, "application/octet-stream")},
        )
        return {**timed_transcript(answer), "model": model}

    @classmethod
    async def speak(
        cls, instance: ProviderInstanceModel, text: str, voice: str | None
    ) -> dict[str, Any]:
        model = str(cls.setting(instance, "speech_model") or cls.speech_model)
        chosen = voice or cls.default_voice
        response = await cls.call(
            instance,
            "/audio/speech",
            json={
                "model": model,
                "voice": chosen,
                "input": text,
                "response_format": "mp3",
            },
            raw=True,
        )
        return {
            "audio_base64": base64.b64encode(response.content).decode(),
            "content_type": response.headers.get("content-type", "audio/mpeg"),
            "model": model,
            "voice": chosen,
        }
