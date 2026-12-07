# SPDX-License-Identifier: AGPL-3.0-or-later
"""Subscription events are published when a write commits, never for a
write that is rolled back.

The GraphQL mutation resolvers once published after the manager call
returned, so a write made inside ``DatabaseManager.rollback_scope`` (a dry
run) announced a row that never existed, and a write made any other way
(REST, a manager in a job) announced nothing at all."""

import asyncio
import json
import uuid
from typing import Any, List, Optional

from zephyrex.lib.Environment import env
from zephyrex.logic.BLL_Auth import TeamManager
from zephyrex.pydantic2.strawberry.bus import subscription_bus

CHANNEL = "teammanager_created"
QUIET_SECONDS = 1.0


async def _next(messages: Any, timeout: float) -> Optional[dict]:
    try:
        return json.loads(await asyncio.wait_for(messages.__anext__(), timeout))  # type: ignore[no-any-return]
    except asyncio.TimeoutError:
        return None


async def _create_team_by_graphql(server, name: str) -> str:
    gql = server.app.state.model_registry.gql
    result = await gql.execute(
        'mutation { createTeam(input: {name: "%s"}) { id } }' % name,
        context_value={"requester_id": env("ROOT_ID")},
    )
    assert result.errors is None, result.errors
    assert result.data is not None
    return str(result.data["createTeam"]["id"])


async def test_a_write_rolled_back_with_its_scope_publishes_nothing(server):
    db_manager = server.app.state.model_registry.database_manager
    async with subscription_bus().subscribe(CHANNEL) as messages:
        with db_manager.rollback_scope():
            await _create_team_by_graphql(server, f"dry-{uuid.uuid4().hex[:8]}")
        assert await _next(messages, QUIET_SECONDS) is None


async def test_a_committed_graphql_create_is_announced_once(server):
    async with subscription_bus().subscribe(CHANNEL) as messages:
        team_id = await _create_team_by_graphql(server, f"live-{uuid.uuid4().hex[:8]}")
        assert await _next(messages, 10) == {"action": "created", "id": team_id}
        assert await _next(messages, QUIET_SECONDS) is None


async def test_a_write_made_outside_graphql_is_announced(server):
    registry = server.app.state.model_registry
    async with subscription_bus().subscribe(CHANNEL) as messages:
        team = TeamManager(model_registry=registry, requester_id=env("ROOT_ID")).create(
            name=f"rest-{uuid.uuid4().hex[:8]}"
        )
        seen: List[Optional[dict]] = [await _next(messages, 10)]
        assert seen == [{"action": "created", "id": str(team.id)}]
