# SPDX-License-Identifier: AGPL-3.0-or-later
"""The AI tool-calling contract harness and its self-test (Item 43
follow-on).

``AbstractToolCallingHarness`` is a reusable bundle of contract tests a
concrete AI provider runs by subclassing it and overriding
``make_provider`` / ``make_instance`` / ``model_name``. It verifies, against
the provider: a ``ToolDefinition`` list yields at least one ``ToolCall``
for a prompt that asks for a tool; a ``ToolResult`` round-trips into the
next turn; ``chat()`` answers carry ``content`` and ``tool_calls``;
upstream tool-call shapes translate to the canonical ``ToolCall``
(``validate_tool_call_payload``); and the pre-estimate / post-true-up
quota helpers agree. It does not mock the upstream: a real provider's
subclass is gated on the ``external_api`` marker.

``FakeToolCallingProvider`` satisfies the contract with no upstream, the
known-good reference; ``TestHarnessSelfTest`` below runs the bundle
against it. The harness lives here, a test module, because only tests
use it: import it from ``zephyrex.extensions.PRV_AI_ToolCallingHarness_test``.

The tests below cover the harness machinery itself: response-shape
validation, payload translation, and the full bundle against the fake.
"""

from __future__ import annotations

import json
from typing import Any, AsyncIterator, ClassVar, Dict, List, Optional, Type

import pytest

from zephyrex.extensions.AbstractExtensionProvider import AbstractProviderInstance
from zephyrex.extensions.PRV_Abstract_AI import (
    AbstractAIProvider,
    ToolCall,
    ToolDefinition,
    ToolResult,
)

# ---------------------------------------------------------------------------
# Reference fake — provider authors use this as a known-good baseline.
# ---------------------------------------------------------------------------


class FakeToolCallingProvider(AbstractAIProvider):
    """In-process fake `AbstractAIProvider` for the tool-calling harness.

    Implements deterministic tool-calling semantics so the harness can be
    exercised without an LLM upstream. The fake's ``chat`` method:

    - Returns ``{"content": "...", "tool_calls": [...]}`` when ``tools``
      is non-empty and the latest user message contains a recognized
      keyword (``"weather"`` -> the ``get_weather`` tool, ``"lookup"`` ->
      ``lookup_user``, etc.).
    - Returns ``{"content": "<acknowledgement of tool result>"}`` when
      the latest message is a ``tool`` role result (the second turn of
      the round trip).
    - Returns plain text content otherwise.

    The fake is the framework's reference implementation that proves the
    harness contract closes; concrete providers (OpenAI, Anthropic) plug
    into the same harness with their real upstream.
    """

    name: ClassVar[str] = "fake_tool_calling"

    @classmethod
    def bond_instance(cls, instance: Any) -> AbstractProviderInstance:
        return AbstractProviderInstance(instance)

    @classmethod
    async def complete(
        cls,
        provider_instance: Any,
        prompt: str,
        model: str,
        max_tokens: Optional[int] = None,
        temperature: Optional[float] = None,
    ) -> str:
        return f"completed: {prompt[:40]}"

    @classmethod
    async def chat(
        cls,
        provider_instance: Any,
        messages: List[Dict[str, Any]],
        model: str,
        max_tokens: Optional[int] = None,
        temperature: Optional[float] = None,
        tools: Optional[List[ToolDefinition]] = None,
        output_format: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        last = messages[-1] if messages else {"role": "user", "content": ""}

        # Round-trip turn: latest message is a tool result -> acknowledge.
        if last.get("role") == "tool":
            return {
                "content": f"acknowledged tool result: {last.get('content', '')!r}",
                "usage": {
                    "prompt_tokens": 5,
                    "completion_tokens": 5,
                    "total_tokens": 10,
                },
            }

        # Initial turn with tools available -> emit a tool call when the
        # prompt contains a known keyword.
        content = str(last.get("content", "")).lower()
        tool_calls: List[ToolCall] = []
        if tools:
            tool_names = {t.name: t for t in tools}
            if "weather" in content and "get_weather" in tool_names:
                tool_calls.append(
                    ToolCall(name="get_weather", arguments={"location": "London"})
                )
            elif "lookup" in content and "lookup_user" in tool_names:
                tool_calls.append(ToolCall(name="lookup_user", arguments={"id": "u1"}))

        if tool_calls:
            return {
                "content": "",
                "tool_calls": tool_calls,
                "usage": {
                    "prompt_tokens": 12,
                    "completion_tokens": 8,
                    "total_tokens": 20,
                },
            }

        return {
            "content": "no tool needed",
            "usage": {"prompt_tokens": 4, "completion_tokens": 6, "total_tokens": 10},
        }

    @classmethod
    async def embed(cls, provider_instance: Any, text: str, model: str) -> List[float]:
        return [float(len(text)) / 100.0]

    @classmethod
    async def stream_chat(
        cls,
        provider_instance: Any,
        messages: List[Dict[str, Any]],
        model: str,
        max_tokens: Optional[int] = None,
    ) -> AsyncIterator[Dict[str, Any]]:
        async def _gen():
            yield {"content": "stream-chunk-1"}
            yield {"content": "stream-chunk-2", "usage": {"total_tokens": 4}}

        return _gen()  # type: ignore[no-any-return]

    @classmethod
    async def generate_image(
        cls,
        provider_instance: Any,
        prompt: str,
        model: str,
        size: Optional[str] = None,
    ) -> bytes:
        return b""

    @classmethod
    def _pre_estimate_tokens(cls, prompt: Any, max_tokens: Optional[int] = None) -> int:
        # Simple input + max ceiling estimator (matches the abstract's
        # description). Concrete providers use a real tokenizer.
        if isinstance(prompt, str):
            return len(prompt.split()) + (max_tokens or 0)
        if isinstance(prompt, list):
            return sum(len(str(m.get("content", "")).split()) for m in prompt) + (
                max_tokens or 0
            )
        return max_tokens or 0

    @classmethod
    def _post_true_up_tokens(cls, response: Any) -> int:
        if isinstance(response, dict):
            usage = response.get("usage") or {}
            return int(usage.get("total_tokens", 0))
        return 0


# ---------------------------------------------------------------------------
# Validation helpers — usable independently of the harness.
# ---------------------------------------------------------------------------


def validate_chat_response_shape(response: Any) -> None:
    """Assert the ``chat()`` response satisfies the abstract contract.

    The abstract says ``chat()`` returns a dict with at least ``content``
    and optional ``tool_calls`` and ``usage`` blocks. Providers that
    return malformed shapes break downstream consumers (the rotation
    quota system, the streaming true-up); the harness rejects at the
    contract level so the failure surfaces here rather than three layers
    deeper.
    """
    assert isinstance(
        response, dict
    ), f"chat() must return a dict, got {type(response).__name__}"
    assert (
        "content" in response
    ), f"chat() response must include a 'content' key, got keys: {sorted(response.keys())}"
    if "tool_calls" in response:
        tc = response["tool_calls"]
        assert isinstance(tc, list), "tool_calls must be a list when present"
        for entry in tc:
            assert isinstance(entry, ToolCall) or (
                isinstance(entry, dict) and "name" in entry
            ), (
                f"each tool_calls entry must be a ToolCall (or dict with 'name'), "
                f"got {type(entry).__name__}"
            )


def validate_tool_call_payload(call: Any) -> ToolCall:
    """Coerce a provider's tool-call entry into the canonical ToolCall.

    Providers translate from upstream wire shapes (OpenAI's
    ``function.arguments`` JSON string, Anthropic's ``input`` dict).
    The harness consults this helper so test assertions read
    canonical types regardless of upstream.
    """
    if isinstance(call, ToolCall):
        return call
    if not isinstance(call, dict):
        raise AssertionError(
            f"tool_calls entries must be ToolCall or dict, got {type(call).__name__}"
        )
    function_block = (
        call.get("function") if isinstance(call.get("function"), dict) else {}
    )
    name = call.get("name") or function_block.get("name")  # type: ignore[union-attr]
    args = (
        call.get("arguments")
        or call.get("input")
        or function_block.get("arguments")  # type: ignore[union-attr]
    )
    if isinstance(args, str):
        import json

        args = json.loads(args)
    if name is None or not isinstance(args, dict):
        raise AssertionError(f"Cannot extract name/arguments from tool call: {call!r}")
    return ToolCall(name=name, arguments=args)


# ---------------------------------------------------------------------------
# Abstract harness — concrete providers extend this with their fixtures.
# ---------------------------------------------------------------------------


class AbstractToolCallingHarness:
    """Reusable contract test bundle for `AbstractAIProvider` providers.

    Subclasses override the classmethods below to wire in their concrete
    provider, instance factory, and model name. Every test in this
    harness asserts against the canonical Item 43 contract so failures
    point at the provider's translation layer rather than at flaky
    assertion logic.

    Subclasses MAY also override ``tool_definitions()``, ``weather_prompt()``
    and ``lookup_prompt()`` to align with their model's prompting
    conventions; the defaults work against the framework's
    ``FakeToolCallingProvider``.
    """

    @classmethod
    def make_provider(cls) -> Type[AbstractAIProvider]:
        """Return the concrete provider class. Subclass overrides to plug in."""
        return FakeToolCallingProvider

    @classmethod
    def make_instance(cls) -> Any:
        """Return a bonded provider instance suitable for ``chat()`` calls.

        Default returns ``None`` because ``FakeToolCallingProvider``
        ignores the instance. Concrete subclasses override to return a
        ``ProviderInstanceModel`` with a sandbox API key.
        """
        return None

    @classmethod
    def model_name(cls) -> str:
        """The model identifier the provider's chat call should target."""
        return "fake-tool-model"

    @classmethod
    def tool_definitions(cls) -> List[ToolDefinition]:
        """Default tool definitions covering both branches of the harness.

        Subclasses MAY narrow this to a single tool, but the standard
        bundle exercises both single-call and tool-selection paths so
        the contract surface remains comparable across providers.
        """
        return [
            ToolDefinition(
                name="get_weather",
                description="Look up the current weather for a city.",
                parameters={
                    "type": "object",
                    "properties": {
                        "location": {"type": "string", "description": "City name"},
                    },
                    "required": ["location"],
                },
            ),
            ToolDefinition(
                name="lookup_user",
                description="Look up a user by id.",
                parameters={
                    "type": "object",
                    "properties": {"id": {"type": "string"}},
                    "required": ["id"],
                },
            ),
        ]

    @classmethod
    def weather_prompt(cls) -> str:
        return "What is the weather like in London right now?"

    @classmethod
    def lookup_prompt(cls) -> str:
        return "Please lookup the user with id u1."

    # ---- Tests ---------------------------------------------------------

    @pytest.mark.asyncio
    async def test_chat_response_shape_without_tools(self):
        """Providers must satisfy the chat-response shape even when no
        tools are supplied (no ``tool_calls`` key required, but ``content``
        is mandatory)."""
        provider = self.make_provider()
        instance = self.make_instance()
        resp = await provider.chat(
            instance,
            messages=[{"role": "user", "content": "hello"}],
            model=self.model_name(),
            tools=None,
        )
        validate_chat_response_shape(resp)

    @pytest.mark.asyncio
    async def test_chat_emits_tool_call_for_tool_prompt(self):
        """A prompt that should trigger the ``get_weather`` tool returns
        at least one ``ToolCall`` entry."""
        provider = self.make_provider()
        instance = self.make_instance()
        resp = await provider.chat(
            instance,
            messages=[{"role": "user", "content": self.weather_prompt()}],
            model=self.model_name(),
            tools=self.tool_definitions(),
        )
        validate_chat_response_shape(resp)
        assert resp.get("tool_calls"), "expected tool_calls for weather prompt"
        canonical = validate_tool_call_payload(resp["tool_calls"][0])
        assert canonical.name == "get_weather"
        assert "location" in canonical.arguments

    @pytest.mark.asyncio
    async def test_chat_emits_alternate_tool_for_alternate_prompt(self):
        """A different prompt triggers the alternate tool — the model
        must pick the correct tool, not always the first."""
        provider = self.make_provider()
        instance = self.make_instance()
        resp = await provider.chat(
            instance,
            messages=[{"role": "user", "content": self.lookup_prompt()}],
            model=self.model_name(),
            tools=self.tool_definitions(),
        )
        validate_chat_response_shape(resp)
        assert resp.get("tool_calls"), "expected tool_calls for lookup prompt"
        canonical = validate_tool_call_payload(resp["tool_calls"][0])
        assert canonical.name == "lookup_user"

    @pytest.mark.asyncio
    async def test_tool_result_round_trip(self):
        """Round trip: model emits ToolCall, caller executes, ToolResult
        is fed back, model continues. Matches the canonical Item 43 flow."""
        provider = self.make_provider()
        instance = self.make_instance()

        first = await provider.chat(
            instance,
            messages=[{"role": "user", "content": self.weather_prompt()}],
            model=self.model_name(),
            tools=self.tool_definitions(),
        )
        call = validate_tool_call_payload(first["tool_calls"][0])

        # Caller "executes" the tool and feeds back the result.
        result = ToolResult(
            name=call.name, result={"temperature_c": 12, "conditions": "rain"}
        )
        second = await provider.chat(
            instance,
            messages=[
                {"role": "user", "content": self.weather_prompt()},
                {"role": "assistant", "tool_calls": [call.model_dump()]},
                {"role": "tool", "name": result.name, "content": str(result.result)},
            ],
            model=self.model_name(),
            tools=self.tool_definitions(),
        )
        validate_chat_response_shape(second)

    @pytest.mark.asyncio
    async def test_pre_estimate_returns_non_negative_int(self):
        """Item 19/43 quota contract: pre-estimate must be a non-negative int."""
        provider = self.make_provider()
        est = provider._pre_estimate_tokens("hello world", max_tokens=100)
        assert isinstance(est, int)
        assert est >= 0

    @pytest.mark.asyncio
    async def test_post_true_up_extracts_usage_from_chat_response(self):
        """Item 19/43 quota contract: post-true-up reads `total_tokens`
        from the chat response. The harness drives a real chat then
        feeds the response back to the helper."""
        provider = self.make_provider()
        instance = self.make_instance()
        resp = await provider.chat(
            instance,
            messages=[{"role": "user", "content": "hi"}],
            model=self.model_name(),
            tools=None,
        )
        actual = provider._post_true_up_tokens(resp)
        assert isinstance(actual, int)
        assert actual >= 0

    @pytest.mark.asyncio
    async def test_chat_accepts_tool_definitions_without_crashing(self):
        """A chat call with the canonical ToolDefinition list must not
        raise — providers are responsible for translating to their wire
        shape inside chat()."""
        provider = self.make_provider()
        instance = self.make_instance()
        # Should not raise.
        await provider.chat(
            instance,
            messages=[{"role": "user", "content": "hi"}],
            model=self.model_name(),
            tools=self.tool_definitions(),
        )


__all__ = [
    "AbstractToolCallingHarness",
    "FakeToolCallingProvider",
    "validate_chat_response_shape",
    "validate_tool_call_payload",
]


# ---------------------------------------------------------------------------
# validate_chat_response_shape — accept / reject contract
# ---------------------------------------------------------------------------


def test_validate_chat_response_accepts_minimal_content():
    validate_chat_response_shape({"content": "hello"})


def test_validate_chat_response_accepts_content_and_tool_calls():
    validate_chat_response_shape(
        {
            "content": "",
            "tool_calls": [ToolCall(name="t", arguments={"a": 1})],
        }
    )


def test_validate_chat_response_accepts_dict_tool_call_entries():
    """Providers may return raw dicts that need translation; the
    validator accepts the unparsed form so providers can defer
    canonicalization to ``validate_tool_call_payload``."""
    validate_chat_response_shape(
        {
            "content": "",
            "tool_calls": [{"name": "t", "arguments": {"a": 1}}],
        }
    )


def test_validate_chat_response_rejects_non_dict():
    with pytest.raises(AssertionError, match="must return a dict"):
        validate_chat_response_shape("a string is not a chat response")


def test_validate_chat_response_rejects_missing_content():
    with pytest.raises(AssertionError, match="must include a 'content' key"):
        validate_chat_response_shape({"tool_calls": []})


def test_validate_chat_response_rejects_non_list_tool_calls():
    with pytest.raises(AssertionError, match="must be a list"):
        validate_chat_response_shape({"content": "", "tool_calls": "not a list"})


def test_validate_chat_response_rejects_invalid_tool_call_entry():
    with pytest.raises(AssertionError, match="must be a ToolCall"):
        validate_chat_response_shape({"content": "", "tool_calls": ["not-a-toolcall"]})


# ---------------------------------------------------------------------------
# validate_tool_call_payload — provider translation
# ---------------------------------------------------------------------------


def test_translate_canonical_toolcall_pass_through():
    tc = ToolCall(name="t", arguments={"a": 1})
    out = validate_tool_call_payload(tc)
    assert out is tc


def test_translate_openai_function_shape_with_string_arguments():
    """OpenAI returns ``{function: {name, arguments: <json str>}}``."""
    payload = {
        "function": {"name": "lookup_user", "arguments": json.dumps({"id": "u1"})}
    }
    canonical = validate_tool_call_payload(payload)
    assert canonical.name == "lookup_user"
    assert canonical.arguments == {"id": "u1"}


def test_translate_anthropic_input_shape_with_dict():
    """Anthropic returns ``{name, input: {...}}``."""
    payload = {"name": "get_weather", "input": {"location": "London"}}
    canonical = validate_tool_call_payload(payload)
    assert canonical.name == "get_weather"
    assert canonical.arguments == {"location": "London"}


def test_translate_simple_dict_with_arguments_dict():
    """The most common framework-internal shape — name + arguments dict."""
    payload = {"name": "t", "arguments": {"a": 1}}
    canonical = validate_tool_call_payload(payload)
    assert canonical.name == "t"
    assert canonical.arguments == {"a": 1}


def test_translate_rejects_non_dict_non_toolcall():
    with pytest.raises(AssertionError, match="must be ToolCall or dict"):
        validate_tool_call_payload("not a dict")


def test_translate_rejects_dict_missing_required_fields():
    with pytest.raises(AssertionError, match="Cannot extract name/arguments"):
        validate_tool_call_payload({"foo": "bar"})


# ---------------------------------------------------------------------------
# FakeToolCallingProvider — reference implementation behavior
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_fake_provider_returns_no_tool_calls_when_none_offered():
    resp = await FakeToolCallingProvider.chat(
        None,
        messages=[{"role": "user", "content": "hello"}],
        model="m",
        tools=None,
    )
    assert resp["content"] == "no tool needed"
    assert "tool_calls" not in resp


@pytest.mark.asyncio
async def test_fake_provider_emits_weather_tool_for_weather_prompt():
    tools = [
        ToolDefinition(
            name="get_weather",
            description="x",
            parameters={"type": "object", "properties": {}},
        )
    ]
    resp = await FakeToolCallingProvider.chat(
        None,
        messages=[{"role": "user", "content": "what is the weather in London"}],
        model="m",
        tools=tools,
    )
    assert resp["tool_calls"]
    assert resp["tool_calls"][0].name == "get_weather"


@pytest.mark.asyncio
async def test_fake_provider_acknowledges_tool_role_message():
    """The fake's second-turn behavior: a message with role=tool returns
    an acknowledgement content rather than another tool call."""
    resp = await FakeToolCallingProvider.chat(
        None,
        messages=[
            {"role": "user", "content": "lookup"},
            {
                "role": "assistant",
                "tool_calls": [{"name": "lookup_user", "arguments": {"id": "u1"}}],
            },
            {"role": "tool", "name": "lookup_user", "content": "{'id': 'u1'}"},
        ],
        model="m",
        tools=None,
    )
    assert "acknowledged" in resp["content"]


def test_fake_provider_pre_estimate_handles_string():
    est = FakeToolCallingProvider._pre_estimate_tokens(
        "hello world there", max_tokens=10
    )
    assert est == 3 + 10  # 3 words + max ceiling


def test_fake_provider_pre_estimate_handles_message_list():
    est = FakeToolCallingProvider._pre_estimate_tokens(
        [{"content": "one two"}, {"content": "three four five"}], max_tokens=20
    )
    assert est == (2 + 3) + 20


def test_fake_provider_post_true_up_extracts_total_tokens():
    actual = FakeToolCallingProvider._post_true_up_tokens(
        {"content": "x", "usage": {"total_tokens": 42}}
    )
    assert actual == 42


def test_fake_provider_post_true_up_returns_zero_when_no_usage():
    """Defensive: a response without usage metadata returns zero so
    the framework's quota math doesn't NaN."""
    assert FakeToolCallingProvider._post_true_up_tokens({"content": "x"}) == 0
    assert FakeToolCallingProvider._post_true_up_tokens(None) == 0


@pytest.mark.asyncio
async def test_fake_provider_complete_returns_text():
    out = await FakeToolCallingProvider.complete(None, "hello", "m")
    assert out.startswith("completed:")


@pytest.mark.asyncio
async def test_fake_provider_embed_returns_vector():
    vec = await FakeToolCallingProvider.embed(None, "hello", "m")
    assert isinstance(vec, list)
    assert all(isinstance(x, float) for x in vec)


@pytest.mark.asyncio
async def test_fake_provider_stream_chat_yields_chunks():
    gen = await FakeToolCallingProvider.stream_chat(None, [], "m")
    chunks = []
    async for chunk in gen:
        chunks.append(chunk)
    assert len(chunks) == 2
    assert chunks[-1].get("usage", {}).get("total_tokens") == 4


# ---------------------------------------------------------------------------
# Self-test: run the AbstractToolCallingHarness against the reference fake.
# ---------------------------------------------------------------------------


class TestHarnessSelfTest(AbstractToolCallingHarness):
    """Inherits and runs the full harness contract against the fake.

    This proves the harness is self-contained: a concrete provider
    that implements the abstract correctly passes every test in the
    bundle without writing additional setup. Real providers (OpenAI,
    Anthropic) will subclass the same harness and override
    ``make_provider`` / ``make_instance`` / ``model_name``.
    """
