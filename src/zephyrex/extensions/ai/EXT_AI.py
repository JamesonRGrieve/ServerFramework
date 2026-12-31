# SPDX-License-Identifier: AGPL-3.0-or-later
"""AI models: chat (with tool calls), text completion, embeddings, images,
transcription and speech, across OpenAI, Anthropic, Google, Azure OpenAI,
DeepSeek, xAI, Hugging Face, ElevenLabs and any OpenAI-compatible server
(Ollama, vLLM, LM Studio, Bifrost, AGInYourPC).

Each provider instance is one account or server: its API key, address
and model. An ability rotates over the instances of the providers that
offer it, so speech never lands on a chat-only model.

Messages are provider-neutral, and each provider translates them::

    {"role": "system" | "user" | "assistant" | "tool",
     "content": str | None,
     "images": [url or data: URL],                     # user, optional
     "tool_calls": [{"id", "name", "arguments": str}],  # assistant
     "tool_call_id": str}                               # tool

Tools take the OpenAI function-tool shape: ``{"type": "function",
"function": {"name", "description", "parameters": <JSON Schema>}}``.

A chat answers ``{"message": {"role": "assistant", "content",
"tool_calls"}, "finish_reason": "stop" | "tool_calls" | "length" | ...,
"model", "usage": {"input_tokens", "output_tokens"}}``. The tokens each
call uses are recorded against its instance (ProviderInstanceUsage), and
against the user it ran for when one is named.

A text completion continues one prompt as it stands, with no chat template
around it (the prompt carries its own markup): it answers ``{"text",
"finish_reason", "model", "usage"}``, and only providers that declare
:data:`TEXT_COMPLETION` serve it.
"""

import asyncio
import base64
import binascii
import json
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Mapping
from contextlib import aclosing, asynccontextmanager
from dataclasses import dataclass
from typing import Any, ClassVar

from fastapi import HTTPException, status

from zephyrex.extensions.AbstractExtensionProvider import (
    AbstractStaticExtension,
    AbstractStaticProvider,
    InstanceSetting,
    ability,
)
from zephyrex.extensions.ai.Decide import (
    JSON_RESPONSE_FORMAT,
    answer_scores,
    batch_questions,
    decide_message,
    read_answers,
)
from zephyrex.extensions.ExternalErrors import (
    BaseExternalError,
    InvalidInputExternalError,
    PermanentExternalError,
    TransientExternalError,
)
from zephyrex.lib.Dependencies import Dependencies
from zephyrex.lib.Logging import logger
from zephyrex.lib.OffLoop import keep_off_loop, off_loop
from zephyrex.logic.BLL_Providers import ProviderInstanceModel

AI_REQUEST_TIMEOUT_SECONDS = 120.0
DEFAULT_MAX_TOKENS = 4096
MAX_MESSAGES = 1000
MAX_EMBEDDING_INPUTS = 2048
MAX_AUDIO_BYTES = 25 * 1024 * 1024
# The longest base64 text that can decode to MAX_AUDIO_BYTES: a longer one is
# refused before it is decoded, so an oversized upload never costs its bytes.
MAX_AUDIO_BASE64 = 4 * -(-MAX_AUDIO_BYTES // 3)
MAX_SPEECH_CHARACTERS = 4096
ROLES = ("system", "user", "assistant", "tool")
CHAT, EMBEDDINGS, IMAGES = "chat", "embeddings", "image_generation"
TRANSCRIPTION, SPEECH = "transcription", "text_to_speech"
# Transcription with each segment's start and end (captions, read-along).
TIMED_TRANSCRIPTION = "timed_transcription"
# One prompt continued as it stands (an OpenAI-style /completions, a Horde job).
TEXT_COMPLETION = "text_completion"
# A count of a text's tokens by the model server's own tokenizer.
TOKEN_COUNT = "token_count"
IMAGE_SIZES = ("1024x1024", "1024x1536", "1536x1024", "auto")
# Request fields a caller's ``params`` never replace: what is asked, of which
# model, and how it is answered are the provider's to set.
PROTECTED_REQUEST_FIELDS = frozenset({"messages", "prompt", "model", "stream"})
# An instance's own request fields (an endpoint's extra_body), sent with every
# chat it serves, under the caller's ``params``.
EXTRA_BODY_SETTING = InstanceSetting(
    "extra_body",
    "Extra fields sent with every chat request, as a JSON object",
    multiline=True,
)
# An instance's own request headers, sent with every call it serves (a gateway
# that acts on a field only when a header says so: Bifrost passes
# stop_token_ids on with ``x-bf-passthrough-extra-params: true``).
EXTRA_HEADERS_SETTING = InstanceSetting(
    "extra_headers",
    "Extra headers sent with every request, as a JSON object of name to text",
    multiline=True,
)
# Headers an instance never sets: the credential and the framing are the
# provider's and the HTTP client's.
REFUSED_EXTRA_HEADERS = frozenset(
    {"authorization", "content-type", "content-length", "host", "x-api-key"}
)


def checked_params(params: Any) -> dict[str, Any] | None:
    """``params``: extra request fields, a JSON object (or None)."""
    if params is None:
        return None
    if not isinstance(params, Mapping) or not all(isinstance(k, str) for k in params):
        raise InvalidInputExternalError("params is an object of request fields")
    return dict(params)


def checked_prompt(prompt: Any) -> str:
    """A text completion's prompt: non-empty text, kept exactly as given
    (its whitespace is part of what the model continues)."""
    if not isinstance(prompt, str) or not prompt.strip():
        raise InvalidInputExternalError("prompt is non-empty text")
    return prompt


def _image_reference(url: Any) -> str:
    if not isinstance(url, str) or not url.startswith(
        ("https://", "http://", "data:image/")
    ):
        raise InvalidInputExternalError(
            "an image is an http(s) URL or a data:image/ URL"
        )
    return url


def checked_messages(messages: Any) -> list[dict[str, Any]]:
    """``messages`` in the neutral shape, or an invalid-input error."""
    if not isinstance(messages, list) or not messages:
        raise InvalidInputExternalError("messages is a non-empty list")
    if len(messages) > MAX_MESSAGES:
        raise InvalidInputExternalError(f"at most {MAX_MESSAGES} messages")
    checked = []
    for message in messages:
        if not isinstance(message, dict) or message.get("role") not in ROLES:
            raise InvalidInputExternalError(
                f"each message is an object whose role is one of {', '.join(ROLES)}"
            )
        content = message.get("content")
        if content is not None and not isinstance(content, str):
            raise InvalidInputExternalError("a message's content is text")
        role = message["role"]
        entry: dict[str, Any] = {"role": role, "content": content}
        if message.get("images"):
            if role != "user":
                raise InvalidInputExternalError("only a user message has images")
            entry["images"] = [_image_reference(u) for u in message["images"]]
        if role == "assistant" and message.get("tool_calls"):
            entry["tool_calls"] = [_tool_call(c) for c in message["tool_calls"]]
        if role == "tool":
            if not isinstance(message.get("tool_call_id"), str):
                raise InvalidInputExternalError("a tool message has a tool_call_id")
            entry["tool_call_id"] = message["tool_call_id"]
        checked.append(entry)
    return checked


def _tool_call(call: Any) -> dict[str, str]:
    if not isinstance(call, dict) or not all(
        isinstance(call.get(k), str) for k in ("id", "name", "arguments")
    ):
        raise InvalidInputExternalError(
            "a tool call is {id, name, arguments} with arguments as JSON text"
        )
    return {"id": call["id"], "name": call["name"], "arguments": call["arguments"]}


def checked_tools(tools: Any) -> list[dict[str, Any]] | None:
    """``tools`` in the OpenAI function-tool shape, or None for no tools."""
    if not tools:
        return None
    if not isinstance(tools, list):
        raise InvalidInputExternalError("tools is a list")
    for tool in tools:
        function = tool.get("function") if isinstance(tool, dict) else None
        if (
            not isinstance(tool, dict)
            or tool.get("type") != "function"
            or not isinstance(function, dict)
            or not isinstance(function.get("name"), str)
        ):
            raise InvalidInputExternalError(
                'a tool is {"type": "function", "function": {"name", '
                '"description", "parameters"}}'
            )
    return list(tools)


def checked_texts(texts: Any) -> list[str]:
    if isinstance(texts, str):
        texts = [texts]
    if (
        not isinstance(texts, list)
        or not texts
        or not all(isinstance(t, str) and t for t in texts)
    ):
        raise InvalidInputExternalError("texts is a non-empty list of text")
    if len(texts) > MAX_EMBEDDING_INPUTS:
        raise InvalidInputExternalError(f"at most {MAX_EMBEDDING_INPUTS} texts")
    return texts


def audio_bytes(audio_base64: str) -> bytes:
    if len(audio_base64) > MAX_AUDIO_BASE64:
        raise InvalidInputExternalError(
            f"audio is at most {MAX_AUDIO_BYTES // (1024 * 1024)} MiB"
        )
    try:
        audio = base64.b64decode(audio_base64, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise InvalidInputExternalError("audio_base64 is not base64") from exc
    if not audio:
        raise InvalidInputExternalError("the audio is empty")
    if len(audio) > MAX_AUDIO_BYTES:
        raise InvalidInputExternalError(
            f"audio is at most {MAX_AUDIO_BYTES // (1024 * 1024)} MiB"
        )
    return audio


def speech_text(text: str) -> str:
    if not text or not text.strip() or len(text) > MAX_SPEECH_CHARACTERS:
        raise InvalidInputExternalError(
            f"speech text is 1-{MAX_SPEECH_CHARACTERS} characters"
        )
    return text


def image_size(size: str) -> str:
    if size not in IMAGE_SIZES:
        raise InvalidInputExternalError(
            f"size is one of {', '.join(IMAGE_SIZES)}, not {size!r}"
        )
    return size


def flatten_messages(messages: list[dict[str, Any]]) -> str:
    """A conversation as one labelled prompt, tool calls included."""
    lines: list[str] = []
    for message in messages:
        role = str(message["role"]).capitalize()
        if message.get("content"):
            lines.append(f"{role}: {message['content']}")
        for call in message.get("tool_calls") or []:
            lines.append(f"{role} (tool call): {call['name']}({call['arguments']})")
    return "\n".join(lines)


def chat_answer(
    content: str | None,
    tool_calls: list[dict[str, str]] | None,
    finish_reason: str | None,
    model: str,
    input_tokens: int | None,
    output_tokens: int | None,
) -> dict[str, Any]:
    return {
        "message": {
            "role": "assistant",
            "content": content,
            "tool_calls": tool_calls or None,
        },
        "finish_reason": finish_reason,
        "model": model,
        "usage": {"input_tokens": input_tokens, "output_tokens": output_tokens},
    }


def completion_answer(
    text: str | None,
    finish_reason: str | None,
    model: str,
    input_tokens: int | None,
    output_tokens: int | None,
) -> dict[str, Any]:
    """A text completion's answer: the continuation, why it stopped, the
    model that wrote it and the tokens used."""
    return {
        "text": text or "",
        "finish_reason": finish_reason,
        "model": model,
        "usage": {"input_tokens": input_tokens, "output_tokens": output_tokens},
    }


@dataclass
class PrimedStream:
    """A chat stream whose first event has arrived: what the rotation hands
    back once an instance has started answering, so a failure before the
    first delta moves on to the next instance and one after it ends the
    stream. Iterating it yields that first event, then the rest."""

    first: dict[str, Any]
    rest: AsyncIterator[dict[str, Any]]

    async def __aiter__(self) -> AsyncGenerator[dict[str, Any], None]:
        try:
            yield self.first
            async for event in self.rest:
                yield event
        finally:
            # A reader that stops early ends the provider's stream now, not
            # when it is collected, so what it used is recorded.
            await _closed(self.rest)


async def _closed(events: AsyncIterator[dict[str, Any]]) -> None:
    close = getattr(events, "aclose", None)
    if close is not None:
        await close()


def sse_data(line: str) -> str | None:
    """A server-sent event line's data, or None for any other line."""
    if not line.startswith("data:"):
        return None
    return line[len("data:") :].strip()


def arguments_text(arguments: Any) -> str:
    """A tool call's arguments as JSON text, whichever form they came in."""
    return arguments if isinstance(arguments, str) else json.dumps(arguments or {})


def model_ids(answer: Any) -> list[str] | None:
    """The model names in a model list (the OpenAI and Anthropic shape,
    ``{"data": [{"id"}]}``; Gemini's ``models/`` prefix dropped), or None
    when the answer isn't one."""
    listed = answer.get("data") if isinstance(answer, Mapping) else None
    if not isinstance(listed, list):
        return None
    return [
        model["id"].removeprefix("models/")
        for model in listed
        if isinstance(model, Mapping) and isinstance(model.get("id"), str)
    ]


class AbstractAIProvider(AbstractStaticProvider):
    """An AI model API; each instance is one account or server. A provider
    declares the abilities it offers (``chat``, ``embeddings``,
    ``image_generation``, ``transcription``, ``text_to_speech``) and
    implements those methods."""

    name: ClassVar[str] = ""
    friendly_name: ClassVar[str] = ""
    description: ClassVar[str] = ""
    _abilities: ClassVar[set[str]] = {CHAT}
    _env: ClassVar[dict[str, Any]] = {}
    http_timeout_seconds: ClassVar[float] = AI_REQUEST_TIMEOUT_SECONDS

    @classmethod
    def unsupported(cls, what: str) -> PermanentExternalError:
        return PermanentExternalError(
            f"{cls.friendly_name} does not offer {what}", provider=cls.name
        )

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
        """One chat turn in this provider's API: a :func:`chat_answer`.
        ``max_tokens`` None asks for no limit of the caller's; ``params``
        are extra request fields (:meth:`request_params`), translated where
        the API names them differently and dropped where it has none."""
        raise cls.unsupported("chat")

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
        """One chat turn as it is written: ``{"content": …}`` and
        ``{"reasoning": …}`` deltas, then one final ``{"finish_reason",
        "usage", "model", "tool_calls"}``. A provider whose API doesn't
        stream (or whose streaming isn't wired) answers whole: one content
        delta, then the final event."""
        answer = await cls.complete(
            instance, messages, tools, max_tokens, temperature, params=params
        )
        message = answer.get("message") or {}
        if message.get("content"):
            yield {"content": message["content"]}
        yield {
            "finish_reason": answer.get("finish_reason"),
            "usage": answer.get("usage") or {},
            "model": answer.get("model"),
            "tool_calls": message.get("tool_calls"),
        }

    @classmethod
    async def stream(
        cls,
        instance: ProviderInstanceModel,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        max_tokens: int | None = None,
        temperature: float | None = None,
        requester_id: str | None = None,
        params: dict[str, Any] | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """:meth:`complete_stream` with its input checked first and its
        tokens recorded when the final event arrives, as :meth:`chat`
        records them (:func:`metered`)."""
        asked = checked_messages(messages)
        events = cls.complete_stream(
            instance,
            asked,
            checked_tools(tools),
            max_tokens,
            temperature,
            params=checked_params(params),
        )
        async with aclosing(
            metered(instance, letters_in(asked), requester_id, events)
        ) as told:
            async for event in told:
                yield event

    @classmethod
    async def open_stream(
        cls, instance: ProviderInstanceModel, *args: Any, **kwargs: Any
    ) -> PrimedStream:
        """:meth:`stream` started: it returns once the first event has
        arrived, so the rotation can still move on when an instance fails
        before answering (a refused key, a stall, a dead server)."""
        return await cls.primed(cls.stream(instance, *args, **kwargs))

    @classmethod
    async def primed(cls, events: AsyncIterator[dict[str, Any]]) -> PrimedStream:
        """``events`` once its first event has arrived; a stream that ends
        before then is a failure the rotation moves on from."""
        try:
            first = await events.__anext__()
        except StopAsyncIteration:
            raise TransientExternalError(
                f"{cls.friendly_name} ended the stream before answering",
                provider=cls.name,
            )
        return PrimedStream(first, events)

    @classmethod
    async def continue_text(
        cls,
        instance: ProviderInstanceModel,
        prompt: str,
        max_tokens: int | None,
        temperature: float | None,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """``prompt`` continued in this provider's API: a :func:`completion_answer`
        (``max_tokens`` and ``params`` as for :meth:`complete`). A provider
        that offers it declares :data:`TEXT_COMPLETION`."""
        raise cls.unsupported("text completion")

    @classmethod
    async def continue_text_stream(
        cls,
        instance: ProviderInstanceModel,
        prompt: str,
        max_tokens: int | None,
        temperature: float | None,
        params: dict[str, Any] | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """:meth:`continue_text` as it is written: ``{"content": …}`` deltas,
        then one final ``{"finish_reason", "usage", "model"}``. Without
        streaming of the provider's own, it answers whole."""
        answer = await cls.continue_text(
            instance, prompt, max_tokens, temperature, params=params
        )
        if answer.get("text"):
            yield {"content": answer["text"]}
        yield {
            "finish_reason": answer.get("finish_reason"),
            "usage": answer.get("usage") or {},
            "model": answer.get("model"),
        }

    @classmethod
    async def complete_text(
        cls,
        instance: ProviderInstanceModel,
        prompt: str,
        max_tokens: int | None = None,
        temperature: float | None = None,
        requester_id: str | None = None,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """:meth:`continue_text`, its tokens recorded as :meth:`chat`
        records them."""
        asked = checked_prompt(prompt)
        left = asked_only(len(asked))
        async with charged_when_left(record_usage, instance, left, requester_id):
            answer = await cls.continue_text(
                instance,
                asked,
                max_tokens,
                temperature,
                params=checked_params(params),
            )
        await keep_off_loop(
            record_usage, instance, answer.get("usage") or {}, requester_id
        )
        return answer

    @classmethod
    async def complete_text_stream(
        cls,
        instance: ProviderInstanceModel,
        prompt: str,
        max_tokens: int | None = None,
        temperature: float | None = None,
        requester_id: str | None = None,
        params: dict[str, Any] | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """:meth:`continue_text_stream`, its tokens recorded when the final
        event arrives (:func:`metered`)."""
        asked = checked_prompt(prompt)
        events = cls.continue_text_stream(
            instance,
            asked,
            max_tokens,
            temperature,
            params=checked_params(params),
        )
        async with aclosing(
            metered(instance, len(asked), requester_id, events)
        ) as told:
            async for event in told:
                yield event

    @classmethod
    async def open_text_stream(
        cls, instance: ProviderInstanceModel, *args: Any, **kwargs: Any
    ) -> PrimedStream:
        """:meth:`complete_text_stream` started, as :meth:`open_stream`."""
        return await cls.primed(cls.complete_text_stream(instance, *args, **kwargs))

    @classmethod
    def request_params(
        cls, instance: ProviderInstanceModel, params: dict[str, Any] | None
    ) -> dict[str, Any]:
        """The extra request fields for a call on ``instance``: its
        ``extra_body`` setting (when the provider declares it), then the
        caller's ``params`` over it, less :data:`PROTECTED_REQUEST_FIELDS`.
        A malformed ``extra_body`` is the instance's fault, so the rotation
        moves on (transient)."""
        merged: dict[str, Any] = {}
        if any(s.key == EXTRA_BODY_SETTING.key for s in cls.instance_settings):
            raw = cls.setting(instance, EXTRA_BODY_SETTING.key)
            if raw and raw.strip():
                try:
                    extra = json.loads(raw)
                except ValueError:
                    extra = None
                if not isinstance(extra, dict):
                    raise TransientExternalError(
                        f"{cls.friendly_name} extra_body is not a JSON object",
                        provider=cls.name,
                    )
                merged.update(extra)
        merged.update(params or {})
        return {k: v for k, v in merged.items() if k not in PROTECTED_REQUEST_FIELDS}

    @classmethod
    def extra_headers(cls, instance: ProviderInstanceModel) -> dict[str, str]:
        """The instance's ``extra_headers`` setting (when the provider
        declares it): name to text. A malformed one, or one naming a header
        of :data:`REFUSED_EXTRA_HEADERS`, is the instance's fault, so the
        rotation moves on (transient)."""
        if not any(s.key == EXTRA_HEADERS_SETTING.key for s in cls.instance_settings):
            return {}
        raw = cls.setting(instance, EXTRA_HEADERS_SETTING.key)
        if not raw or not raw.strip():
            return {}
        try:
            headers = json.loads(raw)
        except ValueError:
            headers = None
        if not isinstance(headers, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in headers.items()
        ):
            raise TransientExternalError(
                f"{cls.friendly_name} extra_headers is not a JSON object of"
                " name to text",
                provider=cls.name,
            )
        refused = sorted(k for k in headers if k.lower() in REFUSED_EXTRA_HEADERS)
        if refused:
            raise TransientExternalError(
                f"{cls.friendly_name} extra_headers may not set {', '.join(refused)}",
                provider=cls.name,
            )
        return dict(headers)

    @classmethod
    async def chat(
        cls,
        instance: ProviderInstanceModel,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        max_tokens: int | None = None,
        temperature: float | None = None,
        requester_id: str | None = None,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """One chat turn, its tokens recorded against ``instance`` and the
        user named by ``requester_id``."""
        asked = checked_messages(messages)
        left = asked_only(letters_in(asked))
        async with charged_when_left(record_usage, instance, left, requester_id):
            answer = await cls.complete(
                instance,
                asked,
                checked_tools(tools),
                max_tokens,
                temperature,
                params=checked_params(params),
            )
        await keep_off_loop(
            record_usage, instance, answer.get("usage") or {}, requester_id
        )
        return answer

    @classmethod
    async def count_tokens(
        cls, instance: ProviderInstanceModel, text: str
    ) -> int | None:
        """``text``'s length in tokens by the model's own tokenizer, or None
        when the server offers no count (the caller estimates). A provider
        that counts declares :data:`TOKEN_COUNT`."""
        return None

    @classmethod
    async def list_models(cls, instance: ProviderInstanceModel) -> list[str]:
        """The models ``instance``'s server offers, by name."""
        raise cls.unsupported("a model list")

    @classmethod
    async def embed(
        cls, instance: ProviderInstanceModel, texts: list[str]
    ) -> dict[str, Any]:
        """``{embeddings: [[float]], model, dimensions}``, one per text."""
        raise cls.unsupported("embeddings")

    @classmethod
    async def image(
        cls, instance: ProviderInstanceModel, prompt: str, size: str
    ) -> dict[str, Any]:
        """``{images: [{base64 | url}], model}``."""
        raise cls.unsupported("image generation")

    @classmethod
    async def transcribe(
        cls,
        instance: ProviderInstanceModel,
        audio: bytes,
        filename: str,
        language: str | None,
    ) -> dict[str, Any]:
        """``{text, model}``."""
        raise cls.unsupported("transcription")

    @classmethod
    async def transcribe_timed(
        cls,
        instance: ProviderInstanceModel,
        audio: bytes,
        filename: str,
        language: str | None,
    ) -> dict[str, Any]:
        """``{text, model, segments: [{start, end, text}]}``, times in seconds."""
        raise cls.unsupported("timed transcription")

    @classmethod
    async def speak(
        cls, instance: ProviderInstanceModel, text: str, voice: str | None
    ) -> dict[str, Any]:
        """``{audio_base64, content_type, model, voice}``."""
        raise cls.unsupported("speech")

    @classmethod
    async def embed_for(
        cls,
        instance: ProviderInstanceModel,
        texts: list[str],
        requester_id: str | None = None,
    ) -> dict[str, Any]:
        """:meth:`embed`, recorded against ``instance`` and the user named
        by ``requester_id`` (as :meth:`chat` records its tokens)."""
        async with charged_when_left(served, instance, {}, requester_id):
            answer = await cls.embed(instance, texts)
        return await keep_off_loop(served, instance, answer, requester_id)

    @classmethod
    async def image_for(
        cls,
        instance: ProviderInstanceModel,
        prompt: str,
        size: str,
        requester_id: str | None = None,
    ) -> dict[str, Any]:
        """:meth:`image`, recorded as :meth:`embed_for` records."""
        async with charged_when_left(served, instance, {}, requester_id):
            answer = await cls.image(instance, prompt, size)
        return await keep_off_loop(served, instance, answer, requester_id)

    @classmethod
    async def transcribe_for(
        cls,
        instance: ProviderInstanceModel,
        audio: bytes,
        filename: str,
        language: str | None,
        requester_id: str | None = None,
    ) -> dict[str, Any]:
        """:meth:`transcribe`, recorded as :meth:`embed_for` records."""
        async with charged_when_left(served, instance, {}, requester_id):
            answer = await cls.transcribe(instance, audio, filename, language)
        return await keep_off_loop(served, instance, answer, requester_id)

    @classmethod
    async def transcribe_timed_for(
        cls,
        instance: ProviderInstanceModel,
        audio: bytes,
        filename: str,
        language: str | None,
        requester_id: str | None = None,
    ) -> dict[str, Any]:
        """:meth:`transcribe_timed`, recorded as :meth:`embed_for` records."""
        async with charged_when_left(served, instance, {}, requester_id):
            answer = await cls.transcribe_timed(instance, audio, filename, language)
        return await keep_off_loop(served, instance, answer, requester_id)

    @classmethod
    async def speak_for(
        cls,
        instance: ProviderInstanceModel,
        text: str,
        voice: str | None,
        requester_id: str | None = None,
    ) -> dict[str, Any]:
        """:meth:`speak`, recorded as :meth:`embed_for` records."""
        async with charged_when_left(served, instance, {}, requester_id):
            answer = await cls.speak(instance, text, voice)
        return await keep_off_loop(served, instance, answer, requester_id)

    @classmethod
    def model(cls, instance: ProviderInstanceModel) -> str:
        return str(cls.setting(instance, "model") or "")

    @classmethod
    def services(cls) -> list[str]:
        return ["ai"]


# What a call's usage is recorded as: its tokens, and (for a call that has
# none, made for a user) the request itself.
USAGE_KEYS = ("input_tokens", "output_tokens", "requests")


def record_usage(
    instance: ProviderInstanceModel,
    usage: Mapping[str, Any],
    requester_id: str | None,
) -> None:
    """Record a call's input and output tokens against ``instance`` (and
    the user it ran for), when an app is running to record them in."""
    from zephyrex.logic.BLL_Providers import ProviderInstanceUsageManager
    from zephyrex.pydantic2.registry import ModelRegistry

    registry = ModelRegistry.attached()
    if registry is None:
        return
    usages = ProviderInstanceUsageManager.as_root(registry)
    for key in USAGE_KEYS:
        if isinstance(usage.get(key), int) and usage[key] > 0:
            usages.create(
                provider_instance_id=instance.id,
                key=key,
                value=usage[key],
                user_id=requester_id,
            )


def estimated_tokens(letters: int) -> int:
    """About how many tokens ``letters`` characters of text are."""
    return (letters + 3) // 4


async def metered(
    instance: ProviderInstanceModel,
    asked: int,
    requester_id: str | None,
    events: AsyncIterator[dict[str, Any]],
) -> AsyncGenerator[dict[str, Any], None]:
    """``events``, their usage recorded when the final one arrives. A stream
    that ends before it (the reader left, or the provider failed midway) has
    still cost what it wrote, and never says how much: what is recorded then
    is an estimate from the ``asked`` characters of text sent and those
    received. A reader who leaves before the first event is charged for the
    text sent; a provider that fails before it is not, as it answered nothing
    and the rotation moves on."""
    written = 0
    opened = ended = False
    try:
        async for event in events:
            opened = True
            if "finish_reason" in event:
                ended = True
                await keep_off_loop(
                    record_usage, instance, event.get("usage") or {}, requester_id
                )
            else:
                written += len(event.get("content") or "")
                written += len(event.get("reasoning") or "")
            yield event
    except asyncio.CancelledError:
        opened = True
        raise
    finally:
        await _closed(events)
        if opened and not ended:
            usage = {
                "input_tokens": estimated_tokens(asked),
                "output_tokens": estimated_tokens(written),
            }
            await keep_off_loop(record_usage, instance, usage, requester_id)


@asynccontextmanager
async def charged_when_left(
    record: Callable[..., Any], *args: Any
) -> AsyncIterator[None]:
    """A call answered whole reports its usage only at its end. When it is
    cancelled before (a chain stopped while a step runs), the provider has
    been asked all the same: ``record`` it, called with ``args``."""
    try:
        yield
    except asyncio.CancelledError:
        await keep_off_loop(record, *args)
        raise


def asked_only(letters: int) -> dict[str, int]:
    """The usage of a call that never answered: about what was sent."""
    return {"input_tokens": estimated_tokens(letters)}


def letters_in(messages: list[dict[str, Any]]) -> int:
    """How many characters of text ``messages`` (checked) hold."""
    return sum(len(message["content"] or "") for message in messages)


def served(
    instance: ProviderInstanceModel,
    answer: dict[str, Any],
    requester_id: str | None,
) -> dict[str, Any]:
    """``answer`` once recorded: the tokens it reports, if any, and, for a
    call made for a user, one request against ``instance`` and that user
    (an image or a voice has no tokens, so the request is its cost)."""
    record_usage(instance, answer.get("usage") or {}, requester_id)
    if requester_id:
        record_usage(instance, {"requests": 1}, requester_id)
    return answer


class EXT_AI(AbstractStaticExtension):
    name: ClassVar[str] = "ai"
    version: ClassVar[str] = "3.0.0"
    description: ClassVar[str] = (
        "AI chat, embeddings, images, transcription and speech across "
        "hosted and self-hosted models"
    )

    _env: ClassVar[dict[str, Any]] = {}
    dependencies: ClassVar[Dependencies] = Dependencies([])
    _abilities: ClassVar[set[str]] = {
        "list_ai_models",
        "list_instance_models",
        "count_tokens",
        "chat",
        "chat_stream",
        "complete_text",
        "complete_text_stream",
        "decide",
        "generate_text",
        "embed",
        "generate_image",
        "transcribe",
        "transcribe_timed",
        "speak",
        "ai_usage",
    }

    @classmethod
    @ability("list_ai_models", authority="open")
    @off_loop
    def list_ai_models(cls) -> list[dict[str, Any]]:
        """The configured model instances: id, name and provider."""
        return cls.instances_of()

    @classmethod
    @ability("list_instance_models", server_only=("as_user",))
    async def list_instance_models(
        cls, instance_id: str, as_user: str | None = None
    ) -> list[str]:
        """The models one instance's server offers (its own model list),
        by name. ``as_user`` asks for an instance that user may use, as
        :meth:`chat`'s ``instance_ids``; one they may not is a 404."""
        if not isinstance(instance_id, str) or not instance_id.strip():
            raise InvalidInputExternalError("instance_id names an instance")
        result: list[str] = await cls.rotate_among(
            [provider.name for provider in cls.providers],
            "list_models",
            as_user=as_user,
            instance_ids=[instance_id],
        )
        return result

    @classmethod
    @ability("count_tokens", server_only=("as_user", "instance_ids"))
    async def count_tokens(
        cls,
        text: str,
        as_user: str | None = None,
        instance_ids: list[str] | None = None,
    ) -> int | None:
        """``text``'s length in tokens by the tokenizer of the model that
        would serve the call (the first instance of the chain that counts:
        llama.cpp, vLLM, KoboldCpp), or None when none can, and the caller
        estimates. ``as_user`` and ``instance_ids`` are as for :meth:`chat`."""
        if not isinstance(text, str):
            raise InvalidInputExternalError("text is text")
        try:
            count: int | None = await cls.rotate_capable(
                TOKEN_COUNT,
                "count_tokens",
                text,
                as_user=as_user,
                instance_ids=instance_ids,
            )
        except HTTPException as exc:
            if exc.status_code != status.HTTP_503_SERVICE_UNAVAILABLE:
                raise
            return None
        return count

    @classmethod
    @ability("chat", server_only=("as_user", "instance_ids", "params"))
    async def chat(
        cls,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        max_tokens: int | None = None,
        temperature: float | None = None,
        *,
        requester_id: str,
        as_user: str | None = None,
        instance_ids: list[str] | None = None,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """One chat turn over the neutral message shape; with ``tools`` the
        model may answer with tool calls for the caller to run. ``params``
        are extra request fields (top_p, stop, seed, response_format, …),
        merged after the call's own; ``max_tokens`` None sends no limit.

        ``as_user`` runs it only on instances that user may use, their own
        first (:meth:`rotate_among`), and records its usage to them;
        ``instance_ids`` names those instances, in order. Without either it
        rotates over the root rotation, as the server's own call."""
        result: dict[str, Any] = await cls.rotate_capable(
            CHAT,
            "chat",
            checked_messages(messages),
            checked_tools(tools),
            max_tokens,
            temperature,
            requester_id,
            checked_params(params),
            as_user=as_user,
            instance_ids=instance_ids,
        )
        return result

    @classmethod
    @ability(
        "chat_stream",
        server_only=("as_user", "instance_ids", "params"),
        agent_invocable=False,
    )
    async def chat_stream(
        cls,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        max_tokens: int | None = None,
        temperature: float | None = None,
        *,
        requester_id: str,
        as_user: str | None = None,
        instance_ids: list[str] | None = None,
        params: dict[str, Any] | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """:meth:`chat` as it is written: ``{"content": …}`` and
        ``{"reasoning": …}`` deltas as the model produces them, then one
        final ``{"finish_reason", "usage", "model", "tool_calls"}``. The
        rotation moves on to the next instance only until the first delta
        arrives; after that, a failure ends the stream (it raises there).
        Usage is recorded when the final event arrives, or estimated for a
        stream that ends before it (:func:`metered`)."""
        primed: PrimedStream = await cls.rotate_capable(
            CHAT,
            "open_stream",
            checked_messages(messages),
            checked_tools(tools),
            max_tokens,
            temperature,
            requester_id,
            checked_params(params),
            as_user=as_user,
            instance_ids=instance_ids,
        )
        async with aclosing(primed.__aiter__()) as events:
            async for event in events:
                yield event

    @classmethod
    @ability("complete_text", server_only=("as_user", "instance_ids", "params"))
    async def complete_text(
        cls,
        prompt: str,
        max_tokens: int | None = None,
        temperature: float | None = None,
        *,
        requester_id: str,
        as_user: str | None = None,
        instance_ids: list[str] | None = None,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """``prompt`` continued as it stands, with no chat template around
        it: ``{text, finish_reason, model, usage}``. Only instances of
        providers that offer text completion serve it; ``as_user``,
        ``instance_ids`` and ``params`` are as for :meth:`chat`."""
        result: dict[str, Any] = await cls.rotate_capable(
            TEXT_COMPLETION,
            "complete_text",
            checked_prompt(prompt),
            max_tokens,
            temperature,
            requester_id,
            checked_params(params),
            as_user=as_user,
            instance_ids=instance_ids,
        )
        return result

    @classmethod
    @ability(
        "complete_text_stream",
        server_only=("as_user", "instance_ids", "params"),
        agent_invocable=False,
    )
    async def complete_text_stream(
        cls,
        prompt: str,
        max_tokens: int | None = None,
        temperature: float | None = None,
        *,
        requester_id: str,
        as_user: str | None = None,
        instance_ids: list[str] | None = None,
        params: dict[str, Any] | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """:meth:`complete_text` as it is written: ``{"content": …}`` deltas,
        then one final ``{"finish_reason", "usage", "model"}``. The rotation
        moves on only until the first delta, as :meth:`chat_stream`."""
        primed: PrimedStream = await cls.rotate_capable(
            TEXT_COMPLETION,
            "open_text_stream",
            checked_prompt(prompt),
            max_tokens,
            temperature,
            requester_id,
            checked_params(params),
            as_user=as_user,
            instance_ids=instance_ids,
        )
        async with aclosing(primed.__aiter__()) as events:
            async for event in events:
                yield event

    @classmethod
    @ability("decide", server_only=("as_user", "instance_ids", "params"))
    async def decide(
        cls,
        state: str,
        questions: dict[str, dict[str, Any]],
        *,
        requester_id: str,
        as_user: str | None = None,
        instance_ids: list[str] | None = None,
        params: dict[str, Any] | None = None,
        token_budget: int | None = None,
    ) -> dict[str, Any]:
        """Questions over ``state`` put to a decision model (the decide
        protocol, :mod:`zephyrex.extensions.ai.Decide`): a chat whose one
        user message is ``{state, questions}`` as JSON, asking for a JSON
        object. Answers ``{answers: {key: answer or None}, scores: {key:
        {option: probability}}, model, usage}``; an answer outside the
        options is None, never used. Name the decider with ``instance_ids``
        (a chat model elsewhere in the rotation would be asked too).

        With ``token_budget``, questions are split into requests that each
        fit it (the state repeats in each), asked together; ``as_user``,
        ``instance_ids`` and ``params`` are as for :meth:`chat`."""
        message = decide_message(state, questions)
        wire = message["questions"]
        keys = list(wire)
        if token_budget is None:
            batches = [keys]
        else:
            if not isinstance(token_budget, int) or token_budget < 1:
                raise InvalidInputExternalError("token_budget is a positive integer")
            batches = [
                [keys[i] for i in batch]
                for batch in batch_questions(
                    len(state),
                    [len(json.dumps({k: wire[k]})) for k in keys],
                    token_budget,
                )
            ]
        fields = {
            "response_format": JSON_RESPONSE_FORMAT,
            **(checked_params(params) or {}),
        }

        async def ask(batch: list[str]) -> dict[str, Any]:
            asked = {"state": state, "questions": {k: wire[k] for k in batch}}
            answer: dict[str, Any] = await cls.chat(
                [{"role": "user", "content": json.dumps(asked)}],
                requester_id=requester_id,
                as_user=as_user,
                instance_ids=instance_ids,
                params=fields,
            )
            return answer

        replies = await asyncio.gather(*(ask(batch) for batch in batches))
        answers: dict[str, Any] = {}
        scores: dict[str, Any] = {}
        usage = {"input_tokens": 0, "output_tokens": 0}
        for batch, reply in zip(batches, replies):
            asked = {k: wire[k] for k in batch}
            content = (reply.get("message") or {}).get("content")
            answers.update(read_answers(asked, content))
            scores.update(answer_scores(asked, content))
            for key in usage:
                usage[key] += (reply.get("usage") or {}).get(key) or 0
        return {
            "answers": {k: answers[k] for k in keys},
            "scores": scores,
            "model": replies[-1].get("model"),
            "usage": usage,
        }

    @classmethod
    @ability("generate_text", server_only=("as_user", "instance_ids", "params"))
    async def generate_text(
        cls,
        prompt: str,
        max_tokens: int | None = None,
        temperature: float | None = None,
        *,
        requester_id: str,
        as_user: str | None = None,
        instance_ids: list[str] | None = None,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """A reply to one prompt: ``{text, model, usage}`` (``as_user``,
        ``instance_ids`` and ``params`` as for :meth:`chat`)."""
        answer = await cls.chat(
            [{"role": "user", "content": prompt}],
            None,
            max_tokens,
            temperature,
            requester_id=requester_id,
            as_user=as_user,
            instance_ids=instance_ids,
            params=params,
        )
        return {
            "text": answer["message"]["content"] or "",
            "model": answer["model"],
            "usage": answer["usage"],
        }

    @classmethod
    @ability("embed", server_only=("as_user", "instance_ids"))
    async def embed(
        cls,
        texts: list[str],
        requester_id: str,
        as_user: str | None = None,
        instance_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        """An embedding vector per text, recorded against ``requester_id``,
        the user it is made for (``as_user`` and ``instance_ids`` as for
        :meth:`chat`). The requester is required: an embedding made for
        nobody was recorded against nobody."""
        result: dict[str, Any] = await cls.rotate_capable(
            EMBEDDINGS,
            "embed_for",
            checked_texts(texts),
            requester_id,
            as_user=as_user,
            instance_ids=instance_ids,
        )
        return result

    @classmethod
    async def embed_or_none(
        cls, texts: list[str], requester_id: str
    ) -> tuple[list[list[float]] | None, str | None]:
        """An embedding vector per text and the model that made them, made
        for ``requester_id`` and recorded against them; ``(None, None)``
        when no instance could embed them, with one warning saying why.
        For a caller that carries on without embeddings (a memory kept and
        recalled by its words) rather than failing."""
        try:
            found = await cls.embed(texts, requester_id=requester_id)
        except (HTTPException, BaseExternalError) as exc:
            logger.warning("No embedding for {}: {}", requester_id, exc)
            return None, None
        return found.get("embeddings") or None, found.get("model")

    @classmethod
    @ability("generate_image", server_only=("as_user", "instance_ids"))
    async def generate_image(
        cls,
        prompt: str,
        size: str = "1024x1024",
        *,
        requester_id: str,
        as_user: str | None = None,
        instance_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        """An image for ``prompt`` (``requester_id``, ``as_user`` and
        ``instance_ids`` as for :meth:`embed`)."""
        if not prompt or not prompt.strip():
            raise InvalidInputExternalError("an image needs a prompt")
        result: dict[str, Any] = await cls.rotate_capable(
            IMAGES,
            "image_for",
            prompt,
            image_size(size),
            requester_id,
            as_user=as_user,
            instance_ids=instance_ids,
        )
        return result

    @classmethod
    @ability("transcribe", server_only=("as_user", "instance_ids"))
    async def transcribe(
        cls,
        audio_base64: str,
        filename: str = "audio.mp3",
        language: str | None = None,
        *,
        requester_id: str,
        as_user: str | None = None,
        instance_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        """The text spoken in the audio (mp3, wav, m4a, ogg, webm, flac);
        ``requester_id``, ``as_user`` and ``instance_ids`` as for
        :meth:`embed`."""
        result: dict[str, Any] = await cls.rotate_capable(
            TRANSCRIPTION,
            "transcribe_for",
            audio_bytes(audio_base64),
            filename,
            language,
            requester_id,
            as_user=as_user,
            instance_ids=instance_ids,
        )
        return result

    @classmethod
    @ability("transcribe_timed", server_only=("as_user", "instance_ids"))
    async def transcribe_timed(
        cls,
        audio_base64: str,
        filename: str = "audio.mp3",
        language: str | None = None,
        *,
        requester_id: str,
        as_user: str | None = None,
        instance_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        """The text spoken in the audio, in segments with their start and end
        (seconds): what captions and transcripts are made from.
        ``requester_id``, ``as_user`` and ``instance_ids`` as for
        :meth:`embed`."""
        result: dict[str, Any] = await cls.rotate_capable(
            TIMED_TRANSCRIPTION,
            "transcribe_timed_for",
            audio_bytes(audio_base64),
            filename,
            language,
            requester_id,
            as_user=as_user,
            instance_ids=instance_ids,
        )
        return result

    @classmethod
    @ability("speak", server_only=("as_user", "instance_ids"))
    async def speak(
        cls,
        text: str,
        voice: str | None = None,
        *,
        requester_id: str,
        as_user: str | None = None,
        instance_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        """``text`` as speech: base64 audio and its content type
        (``requester_id``, ``as_user`` and ``instance_ids`` as for
        :meth:`embed`)."""
        result: dict[str, Any] = await cls.rotate_capable(
            SPEECH,
            "speak_for",
            speech_text(text),
            voice,
            requester_id,
            as_user=as_user,
            instance_ids=instance_ids,
        )
        return result

    @classmethod
    @ability("ai_usage")
    @off_loop
    def ai_usage(cls) -> list[dict[str, Any]]:
        """Tokens used per model instance: input and output totals."""
        from zephyrex.logic.BLL_Providers import ProviderInstanceUsageManager

        root = cls.root
        if root is None:
            return []
        usages = ProviderInstanceUsageManager.as_root(root.model_registry)
        counted = ("input_tokens", "output_tokens")
        totals: dict[str, dict[str, Any]] = {
            instance["id"]: {**instance, "input_tokens": 0, "output_tokens": 0}
            for instance in cls.instances_of()
        }
        if not totals:
            return []
        # One query for every instance's usage, not one per instance.
        rows = usages.list(
            filters=[
                usages.DB.provider_instance_id.in_(list(totals)),
                usages.DB.key.in_(counted),
            ]
        )
        for row in rows or []:
            entry = totals.get(str(row.provider_instance_id))
            if entry is not None and row.key in counted:
                entry[row.key] += row.value or 0
        return list(totals.values())
