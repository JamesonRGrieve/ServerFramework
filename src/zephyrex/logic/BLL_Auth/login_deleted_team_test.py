# SPDX-License-Identifier: AGPL-3.0-or-later
"""A member of a soft-deleted team still signs in, and that team is not in
the sign-in's ``teams``.

Sign-in batch-loads the teams and roles of the user's live memberships as
ROOT. Once ROOT's reads were live (soft-deleted rows only on request), a
membership whose team had been deleted on its own found no team in the
map and the lookup raised ``KeyError``: sign-in answered 500. A deleted
team grants nothing, so its membership is left out."""

from typing import Any

from zephyrex.lib.Environment import env
from zephyrex.logic.BLL_Auth import TeamModel
from zephyrex.testing.factories import (
    TEST_PASSWORD,
    add_user_to_team,
    create_team,
    create_user,
)


def test_a_member_of_a_deleted_team_signs_in_without_it(server: Any) -> None:
    registry = server.app.state.model_registry
    member = create_user(server)
    kept = create_team(server, member.id, name="kept on sign-in")
    gone = create_team(server, member.id, name="deleted before sign-in")
    for team in (kept, gone):
        add_user_to_team(server, member.id, team.id, env("ADMIN_ROLE_ID"))
    # The team alone is deleted; the membership stays live.
    TeamModel.DB(registry.DB.manager.Base).delete(
        requester_id=env("ROOT_ID"), model_registry=registry, id=gone.id
    )

    signed_in = server.post(
        "/v1/user/authorize",
        json={"email": member.email, "password": TEST_PASSWORD},
    )

    assert signed_in.status_code == 200, signed_in.text
    teams = {str(entry["team_id"]) for entry in signed_in.json()["teams"]}
    assert str(kept.id) in teams
    assert str(gone.id) not in teams
