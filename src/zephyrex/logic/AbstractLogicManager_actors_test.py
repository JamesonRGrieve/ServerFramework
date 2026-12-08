# SPDX-License-Identifier: AGPL-3.0-or-later
"""``as_root``, ``as_system`` and ``trusted``: the one way to build a manager
that acts as the framework rather than as a user.

``as_root`` is the hand-written ``Manager(requester_id=env("ROOT_ID"), ...)``:
its reads are live, and inside ``audit_reads()`` they include soft-deleted
rows. ``trusted`` is ``as_root`` whose reads stay live even there."""

from typing import Any

from zephyrex.database.AbstractDatabaseEntity import audit_reads
from zephyrex.lib.Environment import env
from zephyrex.logic.BLL_Auth import TeamManager, UserTeamManager
from zephyrex.testing.factories import create_team, create_user


def test_as_root_and_as_system_act_as_the_framework(server: Any) -> None:
    registry = server.app.state.model_registry

    root = TeamManager.as_root(registry)
    system = TeamManager.as_system(registry)

    assert isinstance(root, TeamManager)
    assert str(root.requester.id) == env("ROOT_ID")
    assert str(system.requester.id) == env("SYSTEM_ID")


def test_as_root_passes_constructor_arguments_on(server: Any) -> None:
    registry = server.app.state.model_registry
    user = create_user(server)

    manager = UserTeamManager.as_root(registry, target_id=user.id)

    assert str(manager.target_id) == str(user.id)


def _listed(manager: Any, team_id: str) -> bool:
    return any(str(team.id) == str(team_id) for team in manager.list(id=team_id))


def test_only_a_trusted_read_stays_live_inside_an_audit(server: Any) -> None:
    registry = server.app.state.model_registry
    owner = create_user(server)
    team = create_team(server, owner.id, name="deleted before the audit")
    TeamManager.as_root(registry).delete(id=team.id)

    assert not _listed(TeamManager.as_root(registry), team.id)
    with audit_reads():
        assert _listed(TeamManager.as_root(registry), team.id)
        assert not _listed(TeamManager.trusted(registry), team.id)
