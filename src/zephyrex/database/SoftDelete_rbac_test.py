# SPDX-License-Identifier: AGPL-3.0-or-later
"""A soft-deleted team membership grants nothing: the permission filter's
reads of memberships leave tombstones out like every other read."""

import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import update

from zephyrex.lib.Environment import env
from zephyrex.logic.BLL_Auth import TeamManager, UserTeamModel
from zephyrex.testing.factories import add_user_to_team, create_team, create_user


def test_a_soft_deleted_membership_grants_nothing(
    server: Any, model_registry: Any
) -> None:
    owner, member = create_user(server), create_user(server)
    team = create_team(server, owner.id, name=f"rbac {uuid.uuid4().hex[:8]}")
    add_user_to_team(server, member.id, team.id, env("USER_ROLE_ID"))
    teams = TeamManager(requester_id=member.id, model_registry=model_registry)
    assert team.id in {listed.id for listed in teams.list()}

    UserTeam = UserTeamModel.DB(model_registry.DB.manager.Base)
    session = model_registry.DB.session()
    try:
        session.execute(
            update(UserTeam)
            .where(UserTeam.user_id == member.id, UserTeam.team_id == team.id)
            .values(deleted_at=datetime.now(timezone.utc))
        )
        session.commit()
    finally:
        session.close()

    assert team.id not in {listed.id for listed in teams.list()}
    # The owner's own membership is untouched.
    owners = TeamManager(requester_id=owner.id, model_registry=model_registry)
    assert team.id in {listed.id for listed in owners.list()}
