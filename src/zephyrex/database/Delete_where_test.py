# SPDX-License-Identifier: AGPL-3.0-or-later
"""``delete_where`` soft-deletes every row ``delete`` would let the requester
delete, in one UPDATE and one commit, and nothing else."""

import uuid
from typing import Any, Dict, List

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from zephyrex.lib.Environment import env
from zephyrex.logic.BLL_Auth import TeamModel
from zephyrex.testing.factories import add_user_to_team, create_team, create_user


@pytest.fixture
def teams(server: Any, model_registry: Any) -> Dict[str, Any]:
    """Three teams of A's, two of B's, all named with one tag."""
    a, b = create_user(server), create_user(server)
    tag = f"dw {uuid.uuid4().hex[:8]}"
    mine = [create_team(server, a.id, name=f"{tag} a{i}").id for i in range(3)]
    theirs = [create_team(server, b.id, name=f"{tag} b{i}").id for i in range(2)]
    Team = TeamModel.DB(model_registry.DB.manager.Base)
    return {"a": a, "b": b, "tag": tag, "mine": mine, "theirs": theirs, "Team": Team}


def _live(Team: Any, registry: Any, ids: List[str]) -> List[str]:
    session = registry.DB.session()
    try:
        return sorted(session.scalars(select(Team.id).where(Team.id.in_(ids))).all())
    finally:
        session.close()


def _delete(t: Dict[str, Any], registry: Any, requester: str) -> int:
    Team = t["Team"]
    return int(
        Team.delete_where(
            requester_id=requester,
            model_registry=registry,
            filters=[Team.name.like(f"{t['tag']}%")],
        )
    )


def test_deletes_only_what_the_requester_may_and_counts_it(
    teams, model_registry
) -> None:
    assert _delete(teams, model_registry, teams["a"].id) == 3
    Team = teams["Team"]
    assert _live(Team, model_registry, teams["mine"]) == []
    # B's rows, which A has no DELETE grant on, are untouched.
    assert _live(Team, model_registry, teams["theirs"]) == sorted(teams["theirs"])


def test_a_second_call_deletes_nothing(teams, model_registry) -> None:
    assert _delete(teams, model_registry, teams["a"].id) == 3
    assert _delete(teams, model_registry, teams["a"].id) == 0


def test_the_creator_rule_holds_where_the_permission_allows(
    teams, server, model_registry
) -> None:
    """A is an admin of B's team (DELETE allowed) but did not create it:
    ``delete`` refuses that row, and so does this."""
    add_user_to_team(server, teams["a"].id, teams["theirs"][0], env("ADMIN_ROLE_ID"))
    assert _delete(teams, model_registry, teams["a"].id) == 3
    Team = teams["Team"]
    assert _live(Team, model_registry, teams["theirs"]) == sorted(teams["theirs"])
    # ROOT is held to neither.
    assert _delete(teams, model_registry, env("ROOT_ID")) == 2


def test_a_system_model_is_refused_to_anyone_else(
    teams, model_registry, monkeypatch
) -> None:
    Team = teams["Team"]
    monkeypatch.setattr(Team, "system", True)
    with pytest.raises(HTTPException) as refused:
        _delete(teams, model_registry, teams["a"].id)
    assert refused.value.status_code == 403
    assert _live(Team, model_registry, teams["mine"]) == sorted(teams["mine"])


def test_a_model_with_delete_hooks_runs_them_per_row(
    teams, model_registry, monkeypatch
) -> None:
    Team = teams["Team"]
    before: List[str] = []
    after: List[str] = []
    monkeypatch.setitem(
        Team.hooks["delete"], "before", [lambda row, db: before.append(row.id)]
    )
    monkeypatch.setitem(
        Team.hooks["delete"], "after", [lambda row, db: after.append(row.id)]
    )
    assert _delete(teams, model_registry, teams["a"].id) == 3
    assert sorted(before) == sorted(after) == sorted(teams["mine"])
    assert _live(Team, model_registry, teams["mine"]) == []
    assert _live(Team, model_registry, teams["theirs"]) == sorted(teams["theirs"])
    assert _delete(teams, model_registry, teams["a"].id) == 0
