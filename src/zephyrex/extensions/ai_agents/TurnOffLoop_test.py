# SPDX-License-Identifier: AGPL-3.0-or-later
"""An agent's turn reads and writes its records off the event loop.

Each test holds one synchronous step of a turn (the instance read that
starts it, what it reads before asking the model, a tool's record, the
seats a message wakes, the email triggers a message fires) and checks the
loop kept running other work while it was held, and that the step ran on
another thread."""

from types import SimpleNamespace
from typing import Any, Dict, List

from zephyrex.extensions.ai_agents import AgentTurnExecutor as executor_module
from zephyrex.extensions.ai_agents import BLL_AI_Agents as agents_module
from zephyrex.extensions.ai_agents import EventSources as sources_module
from zephyrex.extensions.ai_agents.AbilitiesOffLoop_test import _runs_off_the_loop
from zephyrex.extensions.ai_agents.AgentTurnExecutor import (
    AgentTurnExecutor,
    TurnContext,
)


def executor() -> AgentTurnExecutor:
    return AgentTurnExecutor(model_registry=None, requester_id="user-1")


class Lifecycle:
    def __init__(self) -> None:
        self.updates: List[Dict[str, Any]] = []

    def update(self, **fields: Any) -> None:
        self.updates.append(fields)


async def test_a_turn_starts_off_the_loop(monkeypatch):
    runner = executor()
    lifecycle = Lifecycle()

    async def turn(instance: Any) -> Dict[str, Any]:
        return {"tool_calls": 0}

    monkeypatch.setattr(runner, "_run_turn", turn)
    summary = await _runs_off_the_loop(
        monkeypatch,
        runner,
        "_begin",
        (SimpleNamespace(id="turn-1"), lifecycle, None),
        lambda: runner.run("turn-1"),
    )
    assert summary == {"status": "succeeded", "tool_calls": 0}
    assert lifecycle.updates[-1]["status"] == "succeeded"


async def test_what_a_turn_reads_before_the_model_is_read_off_the_loop(
    monkeypatch,
):
    runner = AgentTurnExecutor(
        model_registry=None, requester_id="user-1", chat_fn=lambda m, t: None
    )
    turn = TurnContext(
        SimpleNamespace(id="turn-1", payload=None),
        SimpleNamespace(id="root-1"),
        SimpleNamespace(id="agent-1", user_id="user-1"),
        "user-1",
        {},
        None,
    )

    async def converse(*args: Any) -> Dict[str, Any]:
        return {"spoke": False}

    monkeypatch.setattr(runner, "_converse", converse)
    summary = await _runs_off_the_loop(
        monkeypatch,
        runner,
        "_prepare_turn",
        (turn, None, "prompt", None),
        lambda: runner._run_turn(SimpleNamespace(id="turn-1")),
    )
    assert summary == {"spoke": False}


async def test_a_tool_calls_record_is_written_off_the_loop(monkeypatch):
    runner = executor()
    turn = SimpleNamespace(
        invoker=SimpleNamespace(is_allowed=lambda name, allowed: False),
        allowed={},
    )
    told = await _runs_off_the_loop(
        monkeypatch,
        runner,
        "_record",
        None,
        lambda: runner._dispatch_tool("not_granted", {}, turn),
    )
    assert told == ("Refused: you are not permitted to use not_granted.", False)


async def test_the_seats_a_message_wakes_are_read_off_the_loop(monkeypatch):
    message = SimpleNamespace(id="message-1", conversation_id="c-1", content="hi")
    await _runs_off_the_loop(
        monkeypatch,
        agents_module,
        "_woken_seats",
        [],
        lambda: agents_module._wake_agents_for(None, message),
    )


async def test_the_email_triggers_a_message_fires_are_read_off_the_loop(
    monkeypatch,
):
    message = SimpleNamespace(recipients=["agent@example.com"])
    turns = await _runs_off_the_loop(
        monkeypatch,
        sources_module,
        "_email_triggers",
        [],
        lambda: sources_module.receive_email(None, message),
    )
    assert turns == []


async def test_a_fired_turn_is_made_off_the_loop(monkeypatch):
    class Instances:
        def get(self, id: str) -> Any:
            return SimpleNamespace(id=id, status="succeeded")

    class Runner:
        async def run(self, instance_id: str) -> None:
            return None

    turn = await _runs_off_the_loop(
        monkeypatch,
        executor_module,
        "_made_turn",
        ("user-1", Instances(), SimpleNamespace(id="turn-1")),
        lambda: executor_module.fire_turn(None, "agent-1", "hello", executor=Runner()),
    )
    assert turn.id == "turn-1"
