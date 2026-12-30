# SPDX-License-Identifier: AGPL-3.0-or-later
"""Who goes first when a provider instance is full: its ``priorities``
setting, by the call's origin and its user's role, team or plan, and never so
that someone waits for good. Real rotations over real instances; what is
observed is the order in which calls were sent."""

import asyncio
import json
import uuid
from typing import Any, Dict, Iterator, List

import pytest

from zephyrex.extensions.ai.Rotation_in_flight_test import (
    Upstream,
    in_flight_at,
    instance_with,
    waiting_at,
)
from zephyrex.lib.Environment import env
from zephyrex.logic import ProviderInFlight, RequestPriority
from zephyrex.logic.BLL_Auth import TeamModel, UserModel, UserTeamModel
from zephyrex.logic.BLL_Providers import _call_provider
from zephyrex.logic.RequestPriority import (
    AGENT,
    BACKGROUND,
    DEFAULT_PRIORITY,
    STEP_SECONDS,
    calling_as,
    priority_of,
    register_priority_fact,
    rules_from,
)
from zephyrex.logic.RootAccess import create_as, root_delete


class Sent(Upstream):
    """An upstream that takes the call's requester, as the ai extension's
    provider calls do."""

    async def __call__(self, instance: Any, tag: str, requester_id: Any = None) -> str:
        return await super().__call__(instance, tag)


@pytest.fixture(autouse=True)
def nothing_remembered() -> Iterator[None]:
    RequestPriority._cache.clear()
    yield
    RequestPriority._cache.clear()


@pytest.fixture
def registry(extension_app: Any) -> Any:
    return extension_app.state.model_registry


def member(registry: Any, role: str) -> Any:
    """A new user with ``role`` in a new team: (user id, team id)."""
    root, name = env("ROOT_ID"), uuid.uuid4().hex
    user = create_as(UserModel, registry, root, email=f"{name}@example.com")
    team = create_as(TeamModel, registry, root, name=f"Team {name}")
    create_as(
        UserTeamModel,
        registry,
        root,
        user_id=user.id,
        team_id=team.id,
        role_id=env(role),
        enabled=True,
    )
    return user.id, team.id


async def order_sent(
    rotation: Any, instance: Any, calls: List[Dict[str, Any]]
) -> List[str]:
    """The order ``calls`` (each a tag, an origin and a requester) are sent
    in, made one after another while the instance is full."""
    upstream = Sent()
    upstream.held = {"first"}
    first = asyncio.ensure_future(rotation.arotate(upstream, "first"))
    await in_flight_at(upstream, instance, 1)
    queued = []
    for count, call in enumerate(calls, start=1):
        with calling_as(call.get("origin", "request")):
            queued.append(
                asyncio.ensure_future(
                    rotation.arotate(
                        upstream, call["tag"], requester_id=call.get("requester_id")
                    )
                )
            )
        await waiting_at(instance, count)
    upstream.release.set()
    await asyncio.gather(first, *queued)
    return [tag for tag, _ in upstream.sent][1:]


async def test_the_most_urgent_origin_goes_first(provider_instance, rotation_over):
    rules = {"origin": {AGENT: 4, BACKGROUND: 5, "request": 1}}
    instance = instance_with(
        provider_instance, max_in_flight="1", priorities=json.dumps(rules)
    )
    sent = await order_sent(
        rotation_over(instance),
        instance,
        [
            {"tag": "job", "origin": BACKGROUND},
            {"tag": "agent", "origin": AGENT},
            {"tag": "person", "origin": "request"},
            {"tag": "next person", "origin": "request"},
        ],
    )
    assert sent == ["person", "next person", "agent", "job"]


async def test_a_users_team_and_role_count(provider_instance, rotation_over, registry):
    plain, _ = member(registry, "USER_ROLE_ID")
    admin, admins = member(registry, "ADMIN_ROLE_ID")
    # Everyone is the admin of a team they made: that lifts nobody.
    own_team, _ = member(registry, "ADMIN_ROLE_ID")
    favoured, team = member(registry, "USER_ROLE_ID")
    rules = {"role": {f"admin@{admins}": 2}, "team": {team: 1}}
    instance = instance_with(
        provider_instance, max_in_flight="1", priorities=json.dumps(rules)
    )
    sent = await order_sent(
        rotation_over(instance),
        instance,
        [
            {"tag": "plain", "requester_id": plain},
            {"tag": "own team", "requester_id": own_team},
            {"tag": "admin", "requester_id": admin},
            {"tag": "favoured", "requester_id": favoured},
        ],
    )
    assert sent == ["favoured", "admin", "plain", "own team"]


def test_an_argument_names_the_user_only_for_the_server(provider_instance, registry):
    plain, _ = member(registry, "USER_ROLE_ID")
    favoured, team = member(registry, "USER_ROLE_ID")
    instance = instance_with(
        provider_instance,
        max_in_flight="1",
        priorities=json.dumps({"team": {team: 1}}),
    )

    def ranked(rotation_requester: str) -> int:
        step = _call_provider(
            registry, instance, (), {"requester_id": favoured}, rotation_requester
        )
        assert step.priority_from is not None
        return step.priority_from("request")

    assert ranked(plain) == DEFAULT_PRIORITY
    assert ranked(env("ROOT_ID")) == 1


def test_a_plain_role_is_the_one_in_the_instances_team(registry):
    admin, team = member(registry, "ADMIN_ROLE_ID")
    other, _ = member(registry, "ADMIN_ROLE_ID")
    raw = json.dumps({"role": {"admin": 2}})
    rules = rules_from(raw, team)
    assert priority_of(rules, "request", registry, admin) == 2
    assert priority_of(rules, "request", registry, other) == DEFAULT_PRIORITY
    # An instance of no team: a role in just any team says nothing.
    assert rules_from(raw) == {}


def test_a_membership_that_ended_counts_no_more(registry):
    user, team = member(registry, "USER_ROLE_ID")
    rules = {"team": {team: 1}}
    assert priority_of(rules, "request", registry, user) == 1
    root_delete(
        UserTeamModel,
        registry,
        where=lambda db: [db.user_id == user, db.team_id == team],
    )
    RequestPriority._cache.clear()
    assert priority_of(rules, "request", registry, user) == DEFAULT_PRIORITY


def test_nobody_waits_for_good(monkeypatch):
    """A call goes before every more urgent one that came later than its
    steps of priority are worth."""
    now = [1000.0]
    monkeypatch.setattr(ProviderInFlight.time, "monotonic", lambda: now[0])
    gate = ProviderInFlight.Gate(1)
    assert gate._try_take()
    went: List[str] = []
    for name, priority, after in (
        ("last", 5, 0.0),
        ("urgent", 1, STEP_SECONDS * 4 - 1),
        ("urgent, but late", 1, 2.0),
    ):
        now[0] += after
        gate._queue(lambda name=name: went.append(name), priority)
    for _ in range(3):
        gate.release()
    assert went == ["urgent", "last", "urgent, but late"]


def test_the_most_urgent_rule_wins_and_an_unnamed_call_is_the_default():
    register_priority_fact("test_plan", lambda registry, user_id: ["gold", "old"])
    rules = {"origin": {AGENT: 4}, "test_plan": {"gold": 2, "old": 5}}
    try:
        assert priority_of(rules, AGENT, None, "someone") == 2
        assert priority_of(rules, AGENT, None, None) == 4
        assert priority_of(rules, "request", None, None) == DEFAULT_PRIORITY
        assert priority_of({"unknown": {"x": 1}}, AGENT, None, "someone") == 3
    finally:
        RequestPriority._fact_registry.pop("test_plan")


def test_a_fact_that_cannot_be_read_fails_no_call():
    def broken(registry: Any, user_id: str) -> List[str]:
        raise RuntimeError("no database")

    register_priority_fact("test_broken", broken)
    try:
        rules = {"test_broken": {"x": 1}}
        assert priority_of(rules, AGENT, None, "someone") == DEFAULT_PRIORITY
    finally:
        RequestPriority._fact_registry.pop("test_broken")


@pytest.mark.parametrize(
    "raw", [None, "", " ", "not json", "[1]", '{"origin": 3}', '{"origin": {"a": 9}}']
)
def test_rules_that_cannot_be_read_are_none(raw):
    assert rules_from(raw) == {}


def test_the_readable_rules_still_apply():
    raw = '{"origin": {"agent": 4, "x": "1", "y": true}, "role": {"admin": 0}}'
    assert rules_from(raw) == {"origin": {"agent": 4}}
