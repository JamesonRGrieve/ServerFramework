# SPDX-License-Identifier: AGPL-3.0-or-later
"""The invoker reads an ability's authority and its type, not its name.

- ``@ability(authority="server")`` makes an ability one only ROOT or SYSTEM
  may grant, even though it takes a ``requester_id`` (the marker only
  tightens: AbstractExtensionProvider.ability_authority).
- A stream is refused by type, whatever it is named (is_stream): a new
  stream ability is not offered as a tool.
- The never-list wins over any granter: a ROOT grant of take_turn or
  grant_ability does not open them, though both are now marked server."""

from __future__ import annotations

from typing import Any, AsyncIterator, Optional

import pytest

from zephyrex.extensions.AbstractExtensionProvider import (
    SERVER_AUTHORITY,
    ability,
    ability_authority,
)
from zephyrex.extensions.ai_agents import AbilityInvoker as invoker_module
from zephyrex.extensions.ai_agents.AbilityInvoker import (
    AbilityAccessDenied,
    AbilityInvoker,
    may_grant,
)
from zephyrex.extensions.ai_agents.BLL_AI_Agents import AbilityGrant
from zephyrex.extensions.ai_agents.EXT_AI_Agents import EXT_AI_Agents
from zephyrex.lib.Environment import env


class Probe:
    @classmethod
    @ability("marked_turn", authority=SERVER_AUTHORITY)
    async def marked_turn(cls, requester_id: Optional[str] = None) -> dict:
        return {"for": requester_id}

    @classmethod
    @ability("for_a_user")
    async def for_a_user(cls, requester_id: Optional[str] = None) -> dict:
        return {"for": requester_id}

    @classmethod
    @ability("tail_events")
    async def tail_events(
        cls, requester_id: Optional[str] = None
    ) -> AsyncIterator[dict]:
        async def events() -> AsyncIterator[dict]:
            yield {"event": 1}

        return events()


def grant(name: str, granted_by: Optional[str]) -> AbilityGrant:
    return AbilityGrant(
        ability_id=name, name=name, extension="probe", granted_by=granted_by
    )


@pytest.fixture
def invoker(monkeypatch) -> AbilityInvoker:
    monkeypatch.setattr(
        invoker_module,
        "loaded_ability",
        lambda registry, extension, name: getattr(Probe, name, None),
    )
    return AbilityInvoker(model_registry=None, requester_id="user-1")


def test_a_marked_ability_is_the_servers_though_it_takes_a_requester():
    assert not may_grant("user-1", "probe", "marked_turn", Probe.marked_turn)
    assert may_grant(env("ROOT_ID"), "probe", "marked_turn", Probe.marked_turn)
    assert may_grant("user-1", "probe", "for_a_user", Probe.for_a_user)


async def test_a_users_grant_of_a_marked_ability_is_refused_at_use(invoker):
    allowed = {"marked_turn": grant("marked_turn", "user-1")}
    assert invoker.build_tools(allowed) == []
    with pytest.raises(AbilityAccessDenied, match="administrator"):
        await invoker.invoke("marked_turn", {}, allowed)


async def test_a_stream_under_any_name_is_refused(invoker):
    allowed = {"tail_events": grant("tail_events", env("ROOT_ID"))}
    assert invoker.build_tools(allowed) == []
    with pytest.raises(AbilityAccessDenied, match="streams"):
        await invoker.invoke("tail_events", {}, allowed)


def test_the_turn_abilities_are_marked_the_servers():
    assert ability_authority(EXT_AI_Agents.take_turn) == SERVER_AUTHORITY
    assert ability_authority(EXT_AI_Agents.grant_ability) == SERVER_AUTHORITY


@pytest.mark.parametrize("name", ["take_turn", "grant_ability", "thinking_turn"])
async def test_never_invocable_wins_over_a_root_grant(monkeypatch, name):
    """take_turn and grant_ability are refused by their own
    agent_invocable=False marker, thinking_turn as NOT_A_TOOL."""
    ran: list = []

    async def anything(requester_id: Optional[str] = None, **_: Any) -> None:
        ran.append(name)

    monkeypatch.setattr(
        invoker_module,
        "loaded_ability",
        lambda registry, extension, n: getattr(EXT_AI_Agents, n, anything),
    )
    invoker = AbilityInvoker(model_registry=None, requester_id=env("ROOT_ID"))
    allowed = {name: grant(name, env("ROOT_ID"))}
    assert not invoker.is_allowed(name, allowed)
    with pytest.raises(AbilityAccessDenied):
        await invoker.invoke(name, {}, allowed)
    assert ran == []


async def test_a_turn_does_not_offer_a_stream(invoker):
    """A turn builds its tool list through the executor's own schema path,
    not build_tools: a ROOT-granted stream is left out there too, and a
    granted single-result ability is offered."""
    from zephyrex.extensions.ai_agents.AgentTurnExecutor import (
        AgentTurnExecutor,
        TurnContext,
    )

    allowed = {
        "tail_events": grant("tail_events", env("ROOT_ID")),
        "for_a_user": grant("for_a_user", "user-1"),
    }
    turn = TurnContext(
        instance=None,
        root=None,
        agent=None,
        acting="user-1",
        allowed=allowed,
        invoker=invoker,
    )
    executor = AgentTurnExecutor(model_registry=None, requester_id="user-1")
    assert executor._tool_schema("tail_events", turn) is None
    offered = executor._tool_schema("for_a_user", turn)
    assert offered is not None and offered["function"]["name"] == "for_a_user"
