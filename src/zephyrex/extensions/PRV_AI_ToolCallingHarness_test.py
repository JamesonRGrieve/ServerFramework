# SPDX-License-Identifier: AGPL-3.0-or-later
"""The AI tool-calling contract harness and its self-test (Item 43
follow-on).

``AbstractToolCallingHarness`` is a reusable bundle of contract tests a
concrete AI provider runs by subclassing it and overriding
``make_provider`` / ``make_instance`` / ``model_name``. It drives the
provider's own hook, :meth:`ai.EXT_AI.AbstractAIProvider.complete`, and
verifies: a tool list in the OpenAI function shape yields a tool call for
a prompt that asks for a tool; the model picks the right tool of two; a
tool result round-trips into the next turn; every answer is a
``chat_answer`` (``message.content``, ``message.tool_calls`` as
``{id, name, arguments}`` with JSON-text arguments); and upstream
tool-call shapes translate to the canonical ``ToolCall``
(``validate_tool_call_payload``). It does not mock the upstream: a real
provider's subclass is gated on the ``external_api`` marker.

``FakeToolCallingProvider`` satisfies the contract with no upstream, the
known-good reference; ``TestHarnessSelfTest`` below runs the bundle
against it. The harness lives here, a test module, because only tests
use it: import it from ``zephyrex.extensions.PRV_AI_ToolCallingHarness_test``.

``ToolDefinition``, ``ToolCall`` and ``ToolResult`` are the harness's own
provider-neutral types: a harness subclass declares its tools and reads
calls back in these, whatever the upstream's wire shape.
"""

from __future__ import annotations

import json
from typing import Any, ClassVar, Dict, List, Optional, Type

import pytest
from pydantic import BaseModel

from zephyrex.extensions.ai.EXT_AI import AbstractAIProvider, chat_answer

# ---------------------------------------------------------------------------
# Provider-neutral tool types the harness speaks.
# ---------------------------------------------------------------------------


class ToolDefinition(BaseModel):
    """A tool the model may call, before translation to a wire shape."""

    name: str
    description: str
    parameters: dict


class ToolCall(BaseModel):
    """One tool invocation the model asked for."""

    name: str
    arguments: dict


class ToolResult(BaseModel):
    """The caller's outcome of running a ``ToolCall``, fed back as the
    next turn's ``tool`` message."""

    name: str
    result: Any


def tool_specs(definitions: List[ToolDefinition]) -> List[Dict[str, Any]]:
    """``definitions`` in the OpenAI function-tool shape ``complete()``
    takes (the shape ``ai.EXT_AI.checked_tools`` accepts)."""
    return [
        {
            "type": "function",
            "function": {
                "name": d.name,
                "description": d.description,
                "parameters": d.parameters,
            },
        }
        for d in definitions
    ]


# ---------------------------------------------------------------------------
# Reference fake — provider authors use this as a known-good baseline.
# ---------------------------------------------------------------------------

FAKE_MODEL = "fake-tool-model"


class FakeToolCallingProvider(AbstractAIProvider):
    """In-process fake AI provider for the tool-calling harness.

    Implements the provider hook ``complete`` with deterministic
    tool-calling semantics so the harness can be exercised without an LLM
    upstream. It answers with a ``chat_answer``:

    - a tool call when tools are offered and the latest user message
      names a known keyword (``"weather"`` -> ``get_weather``,
      ``"lookup"`` -> ``lookup_user``);
    - an acknowledgement when the latest message is a ``tool`` result
      (the second turn of the round trip);
    - plain text otherwise.
    """

    name: ClassVar[str] = "fake_tool_calling"

    @classmethod
    async def complete(
        cls,
        instance: Any,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None,
        max_tokens: int | None,
        temperature: float | None,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        last = messages[-1] if messages else {"role": "user", "content": ""}

        # Round-trip turn: latest message is a tool result -> acknowledge.
        if last.get("role") == "tool":
            return chat_answer(
                f"acknowledged tool result: {last.get('content', '')!r}",
                None,
                "stop",
                FAKE_MODEL,
                5,
                5,
            )

        # Initial turn with tools available -> call one when the prompt
        # names a known keyword.
        content = str(last.get("content", "")).lower()
        offered = {tool["function"]["name"] for tool in tools or []}
        call: Optional[Dict[str, str]] = None
        if "weather" in content and "get_weather" in offered:
            call = {
                "id": "call-1",
                "name": "get_weather",
                "arguments": json.dumps({"location": "London"}),
            }
        elif "lookup" in content and "lookup_user" in offered:
            call = {
                "id": "call-1",
                "name": "lookup_user",
                "arguments": json.dumps({"id": "u1"}),
            }
        if call is not None:
            return chat_answer(None, [call], "tool_calls", FAKE_MODEL, 12, 8)

        return chat_answer("no tool needed", None, "stop", FAKE_MODEL, 4, 6)


# ---------------------------------------------------------------------------
# Validation helpers — usable independently of the harness.
# ---------------------------------------------------------------------------


def validate_chat_response_shape(response: Any) -> None:
    """Assert ``response`` is a ``chat_answer``: a dict whose ``message``
    carries a ``content`` key and a ``tool_calls`` that is None or a list
    of ``{id, name, arguments}`` with every value text. Providers that
    answer in another shape break the agent loop and the usage records;
    the harness rejects at the contract level so the failure surfaces
    here rather than three layers deeper.
    """
    assert isinstance(
        response, dict
    ), f"complete() must return a dict, got {type(response).__name__}"
    message = response.get("message")
    assert isinstance(
        message, dict
    ), f"the answer must carry a 'message' dict, got keys: {sorted(response.keys())}"
    assert (
        "content" in message
    ), f"the message must include a 'content' key, got keys: {sorted(message.keys())}"
    calls = message.get("tool_calls")
    if calls is None:
        return
    assert isinstance(calls, list), "tool_calls must be a list when present"
    for entry in calls:
        assert isinstance(entry, dict) and all(
            isinstance(entry.get(key), str) for key in ("id", "name", "arguments")
        ), f"each tool call must be {{id, name, arguments}} as text, got {entry!r}"


def validate_tool_call_payload(call: Any) -> ToolCall:
    """Coerce a provider's tool-call entry into the canonical ToolCall.

    Providers translate from upstream wire shapes (OpenAI's
    ``function.arguments`` JSON string, Anthropic's ``input`` dict, the
    framework's ``{id, name, arguments}``). The harness consults this
    helper so test assertions read canonical types regardless of upstream.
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
        args = json.loads(args)
    if name is None or not isinstance(args, dict):
        raise AssertionError(f"Cannot extract name/arguments from tool call: {call!r}")
    return ToolCall(name=name, arguments=args)


def _calls(answer: Dict[str, Any]) -> List[Any]:
    return list(answer["message"].get("tool_calls") or [])


# ---------------------------------------------------------------------------
# Abstract harness — concrete providers extend this with their fixtures.
# ---------------------------------------------------------------------------


class AbstractToolCallingHarness:
    """Reusable contract test bundle for AI providers.

    Subclasses override the classmethods below to wire in their concrete
    provider, instance factory, and model name. Every test drives the
    provider's ``complete`` hook so failures point at the provider's
    translation layer rather than at flaky assertion logic.

    Subclasses MAY also override ``tool_definitions()``, ``weather_prompt()``
    and ``lookup_prompt()`` to align with their model's prompting
    conventions; the defaults work against ``FakeToolCallingProvider``.
    """

    @classmethod
    def make_provider(cls) -> Type[AbstractAIProvider]:
        """Return the concrete provider class. Subclass overrides to plug in."""
        return FakeToolCallingProvider

    @classmethod
    def make_instance(cls) -> Any:
        """Return a provider instance suitable for ``complete()`` calls.

        Default returns ``None`` because ``FakeToolCallingProvider``
        ignores the instance. Concrete subclasses override to return a
        ``ProviderInstanceModel`` with a sandbox API key and its model.
        """
        return None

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

    @classmethod
    async def turn(
        cls, messages: List[Dict[str, Any]], tools: bool = True
    ) -> Dict[str, Any]:
        """One ``complete()`` turn against the provider under test."""
        specs = tool_specs(cls.tool_definitions()) if tools else None
        return await cls.make_provider().complete(
            cls.make_instance(), messages, specs, None, None
        )

    # ---- Tests ---------------------------------------------------------

    @pytest.mark.asyncio
    async def test_answer_shape_without_tools(self):
        """An answer with no tools offered is still a ``chat_answer``."""
        answer = await self.turn([{"role": "user", "content": "hello"}], tools=False)
        validate_chat_response_shape(answer)
        assert not _calls(answer)

    @pytest.mark.asyncio
    async def test_a_tool_prompt_yields_a_tool_call(self):
        """A prompt that asks for the weather calls ``get_weather``."""
        answer = await self.turn([{"role": "user", "content": self.weather_prompt()}])
        validate_chat_response_shape(answer)
        assert _calls(answer), "expected a tool call for the weather prompt"
        canonical = validate_tool_call_payload(_calls(answer)[0])
        assert canonical.name == "get_weather"
        assert "location" in canonical.arguments

    @pytest.mark.asyncio
    async def test_the_model_picks_the_tool_the_prompt_asks_for(self):
        """A different prompt calls the other tool: the model must pick
        the right one, not always the first."""
        answer = await self.turn([{"role": "user", "content": self.lookup_prompt()}])
        validate_chat_response_shape(answer)
        assert _calls(answer), "expected a tool call for the lookup prompt"
        assert validate_tool_call_payload(_calls(answer)[0]).name == "lookup_user"

    @pytest.mark.asyncio
    async def test_tool_result_round_trip(self):
        """Round trip: the model calls a tool, the caller runs it, the
        result goes back as a ``tool`` message, the model continues."""
        first = await self.turn([{"role": "user", "content": self.weather_prompt()}])
        raw = _calls(first)[0]
        call = validate_tool_call_payload(raw)
        result = ToolResult(
            name=call.name, result={"temperature_c": 12, "conditions": "rain"}
        )
        second = await self.turn(
            [
                {"role": "user", "content": self.weather_prompt()},
                {"role": "assistant", "content": None, "tool_calls": [raw]},
                {
                    "role": "tool",
                    "tool_call_id": raw["id"],
                    "content": json.dumps(result.result),
                },
            ]
        )
        validate_chat_response_shape(second)
        assert second["message"]["content"], "the model continues after the result"

    @pytest.mark.asyncio
    async def test_an_answer_reports_its_usage(self):
        """Every answer carries input and output token counts, which the
        framework records against the instance."""
        answer = await self.turn([{"role": "user", "content": "hi"}], tools=False)
        usage = answer["usage"]
        assert isinstance(usage["input_tokens"], int) and usage["input_tokens"] >= 0
        assert isinstance(usage["output_tokens"], int) and usage["output_tokens"] >= 0


__all__ = [
    "AbstractToolCallingHarness",
    "FakeToolCallingProvider",
    "ToolCall",
    "ToolDefinition",
    "ToolResult",
    "tool_specs",
    "validate_chat_response_shape",
    "validate_tool_call_payload",
]


# ---------------------------------------------------------------------------
# validate_chat_response_shape — accept / reject contract
# ---------------------------------------------------------------------------


def _answer(content: Any = "", tool_calls: Any = None) -> Dict[str, Any]:
    return {
        "message": {"role": "assistant", "content": content, "tool_calls": tool_calls}
    }


def test_validate_chat_response_accepts_minimal_content():
    validate_chat_response_shape(_answer("hello"))


def test_validate_chat_response_accepts_content_and_tool_calls():
    validate_chat_response_shape(
        _answer(None, [{"id": "c1", "name": "t", "arguments": '{"a": 1}'}])
    )


def test_validate_chat_response_accepts_the_framework_helper():
    validate_chat_response_shape(chat_answer("hi", None, "stop", "m", 1, 1))


def test_validate_chat_response_rejects_non_dict():
    with pytest.raises(AssertionError, match="must return a dict"):
        validate_chat_response_shape("a string is not a chat response")


def test_validate_chat_response_rejects_a_flat_answer():
    """The pre-EXT_AI shape (content at the top) is not a chat_answer."""
    with pytest.raises(AssertionError, match="must carry a 'message' dict"):
        validate_chat_response_shape({"content": "hello"})


def test_validate_chat_response_rejects_missing_content():
    with pytest.raises(AssertionError, match="must include a 'content' key"):
        validate_chat_response_shape({"message": {"tool_calls": None}})


def test_validate_chat_response_rejects_non_list_tool_calls():
    with pytest.raises(AssertionError, match="must be a list"):
        validate_chat_response_shape(_answer("", "not a list"))


def test_validate_chat_response_rejects_dict_arguments():
    """Arguments travel as JSON text, never a parsed dict."""
    with pytest.raises(AssertionError, match="as text"):
        validate_chat_response_shape(
            _answer("", [{"id": "c1", "name": "t", "arguments": {"a": 1}}])
        )


def test_validate_chat_response_rejects_invalid_tool_call_entry():
    with pytest.raises(AssertionError, match="as text"):
        validate_chat_response_shape(_answer("", ["not-a-toolcall"]))


# ---------------------------------------------------------------------------
# validate_tool_call_payload — provider translation
# ---------------------------------------------------------------------------


def test_translate_canonical_toolcall_pass_through():
    tc = ToolCall(name="t", arguments={"a": 1})
    out = validate_tool_call_payload(tc)
    assert out is tc


def test_translate_the_framework_shape():
    """``{id, name, arguments}`` with JSON-text arguments, as complete()
    answers."""
    payload = {"id": "c1", "name": "lookup_user", "arguments": json.dumps({"id": "u1"})}
    canonical = validate_tool_call_payload(payload)
    assert canonical.name == "lookup_user"
    assert canonical.arguments == {"id": "u1"}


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
# The provider-neutral tool types
# ---------------------------------------------------------------------------


def test_tool_specs_are_what_the_framework_accepts():
    """The harness's translation passes the framework's own tool check."""
    from zephyrex.extensions.ai.EXT_AI import checked_tools

    specs = tool_specs(AbstractToolCallingHarness.tool_definitions())
    assert checked_tools(specs) == specs
    assert [s["function"]["name"] for s in specs] == ["get_weather", "lookup_user"]


def test_tool_definition_required_fields():
    with pytest.raises(Exception):
        ToolDefinition(name="x", description="y")  # missing parameters
    with pytest.raises(Exception):
        ToolDefinition(name="x", parameters={})  # missing description
    with pytest.raises(Exception):
        ToolDefinition(description="y", parameters={})  # missing name


def test_tool_result_accepts_any_result_type():
    for value in ("ok", 42, [1, 2, 3], {"k": "v"}, None):
        assert ToolResult(name="t", result=value).result == value


# ---------------------------------------------------------------------------
# FakeToolCallingProvider — reference implementation behaviour
# ---------------------------------------------------------------------------


def test_the_fake_is_an_ext_ai_provider():
    assert issubclass(FakeToolCallingProvider, AbstractAIProvider)
    assert AbstractAIProvider.__module__ == "zephyrex.extensions.ai.EXT_AI"


@pytest.mark.asyncio
async def test_fake_provider_returns_no_tool_calls_when_none_offered():
    answer = await FakeToolCallingProvider.complete(
        None, [{"role": "user", "content": "what is the weather"}], None, None, None
    )
    assert answer["message"]["content"] == "no tool needed"
    assert answer["message"]["tool_calls"] is None


@pytest.mark.asyncio
async def test_fake_provider_emits_weather_tool_for_weather_prompt():
    specs = tool_specs(
        [
            ToolDefinition(
                name="get_weather",
                description="x",
                parameters={"type": "object", "properties": {}},
            )
        ]
    )
    answer = await FakeToolCallingProvider.complete(
        None,
        [{"role": "user", "content": "what is the weather in London"}],
        specs,
        None,
        None,
    )
    assert answer["finish_reason"] == "tool_calls"
    assert answer["message"]["tool_calls"][0]["name"] == "get_weather"


@pytest.mark.asyncio
async def test_fake_provider_acknowledges_tool_role_message():
    """The fake's second turn: a ``tool`` message gets an acknowledgement
    rather than another tool call."""
    answer = await FakeToolCallingProvider.complete(
        None,
        [
            {"role": "user", "content": "lookup"},
            {"role": "tool", "tool_call_id": "c1", "content": '{"id": "u1"}'},
        ],
        None,
        None,
        None,
    )
    assert "acknowledged" in answer["message"]["content"]


# ---------------------------------------------------------------------------
# Self-test: run the AbstractToolCallingHarness against the reference fake.
# ---------------------------------------------------------------------------


class TestHarnessSelfTest(AbstractToolCallingHarness):
    """Inherits and runs the full harness contract against the fake.

    This proves the harness is self-contained: a concrete provider
    that implements the contract correctly passes every test in the
    bundle without writing additional setup. Real providers subclass the
    same harness and override ``make_provider`` / ``make_instance``.
    """
