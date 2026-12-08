# SPDX-License-Identifier: AGPL-3.0-or-later
"""A team's payment-portal links belong to the team (SECURITY).

Only an admin of the team, through a live membership, may create, change or
remove one; its live members may read them; anyone else sees none of them,
not even a row naming them as its user, and is answered 404 as for a team
they cannot see. A plain member who tries to change one is refused (403, as
for any other team-admin action). A link stays with its team: its team_id
cannot be changed. Checked in the manager, so REST, GraphQL, the SDK and BLL
callers are all held to it."""

import uuid
from typing import Any, Dict

import pytest
from fastapi import HTTPException

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.auth_marketplace.BLL_Auth_Marketplace import (
    TeamPaymentPortalManager,
    TeamPaymentPortalModel,
)
from zephyrex.extensions.auth_marketplace.EXT_Auth_Marketplace import (
    EXT_Auth_Marketplace,
)
from zephyrex.lib.Environment import env
from zephyrex.logic.RootAccess import root_update
from zephyrex.testing.factories import add_user_to_team, create_team, create_user


class TestTeamPortalsBelongToTheTeam(ExtensionServerMixin):
    extension_class = EXT_Auth_Marketplace

    @pytest.fixture
    def team(self, server) -> Dict[str, Any]:
        admin, member, stranger = (create_user(server) for _ in range(3))
        team = create_team(server, admin.id, name=f"Shop {uuid.uuid4().hex[:8]}")
        add_user_to_team(server, member.id, team.id, env("USER_ROLE_ID"))
        other = create_team(server, admin.id, name=f"Other {uuid.uuid4().hex[:8]}")
        return {
            "registry": server.app.state.model_registry,
            "admin": admin,
            "member": member,
            "stranger": stranger,
            "team_id": team.id,
            "other_team_id": other.id,
        }

    @staticmethod
    def _as(team: Dict[str, Any], who: str) -> TeamPaymentPortalManager:
        requester = env("ROOT_ID") if who == "root" else team[who].id
        return TeamPaymentPortalManager(
            requester_id=requester, model_registry=team["registry"]
        )

    def _portal(self, team: Dict[str, Any], **fields: Any) -> Any:
        return self._as(team, "admin").create(
            team_id=team["team_id"],
            payment_portal_id=f"portal-{uuid.uuid4().hex[:8]}",
            customer_id="cus_team",
            **fields,
        )

    @staticmethod
    def _refused(call: Any, status: int) -> None:
        with pytest.raises(HTTPException) as refused:
            call()
        assert refused.value.status_code == status, refused.value.detail

    # Create

    def test_someone_outside_the_team_cannot_link_a_portal_to_it(self, team):
        self._refused(
            lambda: self._as(team, "stranger").create(
                team_id=team["team_id"],
                payment_portal_id="portal-x",
                customer_id="cus_attacker",
            ),
            404,
        )
        assert self._as(team, "admin").list() == []

    def test_a_plain_member_cannot_link_a_portal_to_the_team(self, team):
        self._refused(
            lambda: self._as(team, "member").create(
                team_id=team["team_id"],
                payment_portal_id="portal-x",
                customer_id="cus_member",
            ),
            403,
        )
        assert self._as(team, "admin").list() == []

    def test_an_admin_links_a_portal_and_members_see_it(self, team):
        made = self._portal(team)
        assert made.team_id == team["team_id"]
        for who in ("admin", "member"):
            assert [p.id for p in self._as(team, who).list()] == [made.id]
            assert self._as(team, who).get(id=made.id).id == made.id

    # Read

    def test_someone_outside_the_team_sees_none_of_its_portals(self, team):
        made = self._portal(team)
        stranger = self._as(team, "stranger")
        self._refused(lambda: stranger.get(id=made.id), 404)
        assert stranger.list() == []
        assert stranger.search(team_id={"eq": team["team_id"]}) == []

    def test_a_row_naming_an_outsider_as_its_user_does_not_open_it_to_them(self, team):
        """The generic filter lets a row's user and creator read it; a
        team's portal is the team's, so an outsider named on it sees and
        changes nothing."""
        # The admin's link, then named to the outsider (as ROOT can): a row
        # ROOT itself created is kept from everyone else, so it would not
        # show what an outsider named on a team's row may do.
        made = self._portal(team)
        root_update(
            TeamPaymentPortalModel,
            team["registry"],
            made.id,
            user_id=team["stranger"].id,
        )
        stranger = self._as(team, "stranger")
        self._refused(lambda: stranger.get(id=made.id), 404)
        assert stranger.list() == []
        self._refused(lambda: stranger.update(made.id, customer_id="cus_x"), 404)
        self._refused(lambda: stranger.delete(made.id), 404)
        assert self._as(team, "admin").get(id=made.id).customer_id == "cus_team"

    # Update and delete

    def test_someone_outside_the_team_cannot_change_or_remove_a_portal(self, team):
        made = self._portal(team)
        stranger = self._as(team, "stranger")
        self._refused(lambda: stranger.update(made.id, customer_id="cus_attacker"), 404)
        self._refused(lambda: stranger.delete(made.id), 404)
        assert self._as(team, "admin").get(id=made.id).customer_id == "cus_team"

    def test_a_plain_member_cannot_change_or_remove_a_portal(self, team):
        made = self._portal(team)
        member = self._as(team, "member")
        self._refused(lambda: member.update(made.id, customer_id="cus_member"), 403)
        self._refused(lambda: member.delete(made.id), 403)
        assert self._as(team, "admin").get(id=made.id).customer_id == "cus_team"

    def test_an_admin_changes_and_removes_a_portal(self, team):
        made = self._portal(team)
        admin = self._as(team, "admin")
        assert admin.update(made.id, customer_id="cus_new").customer_id == "cus_new"
        admin.delete(made.id)
        assert admin.list() == []

    def test_a_portal_stays_with_its_team(self, team):
        made = self._portal(team)
        self._refused(
            lambda: self._as(team, "admin").update(
                made.id, team_id=team["other_team_id"]
            ),
            422,
        )
        assert self._as(team, "admin").get(id=made.id).team_id == team["team_id"]
