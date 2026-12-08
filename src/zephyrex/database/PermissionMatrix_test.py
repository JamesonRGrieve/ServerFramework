# SPDX-License-Identifier: AGPL-3.0-or-later
"""The permission matrix: for every table StaticPermissions governs, who may
VIEW, EDIT, DELETE and SHARE a record, asked of every actor on every path,
against a table declared here.

Today's HIGHs (members editing teams, invitations, a dead "Invitees" branch)
were found by luck: nothing asked the filter, level by level, what each kind
of user gets. Here each table declares its answer (most by naming the
generic rule they follow, so a table that deviates stands out in review),
and the answer is asked three ways: the SQL filter (list and search), the
single-record check, and the model's own manager (what a request runs, with
its overrides and hooks). Any path that disagrees with the declaration, or
with another path, fails.

A cell that fails on main today is a finding, marked
``xfail(strict=True)`` with its reason in ``FINDINGS``: its owner fixes it,
and the fix turns the cell XPASS, which fails the run until the mark is
dropped. The actors and the world are in ``zephyrex.testing.permission_matrix``.
"""

from typing import Any, Dict, FrozenSet, Iterable, List, Optional, Tuple

import pytest
from fastapi import HTTPException

from zephyrex.lib.Environment import env
from zephyrex.testing.permission_matrix import (
    ACTORS,
    GRANTED,
    LEVELS,
    REFUSED,
    ask_check,
    ask_filter,
    ask_manager,
    build_world,
    fresh_record,
    governed,
    managers_by_table,
    record_for,
    shape,
)

Rule = Dict[str, FrozenSet[str]]


def rule(
    view: Iterable[str],
    edit: Iterable[str],
    delete: Optional[Iterable[str]] = None,
    share: Optional[Iterable[str]] = None,
) -> Rule:
    """Who is granted each level (ROOT always is)."""
    edit = frozenset(edit)
    return {
        "VIEW": frozenset(view) | {"root"},
        "EDIT": edit | {"root"},
        "DELETE": (edit if delete is None else frozenset(delete)) | {"root"},
        "SHARE": (edit if share is None else frozenset(share)) | {"root"},
    }


# Who sees a team's records: its live members and the live members of its
# sub-teams (a member's reach walks up through parent teams, never down). A
# pending invitation is not a membership.
TEAM_VIEWERS = frozenset({"creator", "admin", "member", "sub_member"})
EVERYONE = frozenset(ACTORS)

# --- The generic rules (DB.Permissions.md) -------------------------------
# A record in a team: its team's viewers see it; its creator and the team's
# admins edit, delete and share it.
TEAM_RECORD = rule(view=TEAM_VIEWERS, edit={"creator", "admin"})
# A record in no team: its creator's (owner's) alone.
OWN_RECORD = rule(view={"creator"}, edit={"creator"})
# A system table: everyone views; only ROOT and SYSTEM change it.
SYSTEM_TABLE = rule(view=EVERYONE, edit=())

# --- Tables with rules of their own ---------------------------------------
# users (the record is the creator's account): a user sees themselves and
# those sharing a live team hierarchy with them, either way; only they
# change their account.
USERS = rule(
    view={"creator", "admin", "member", "sub_member", "parent_member"},
    edit={"creator"},
)
# roles (a role of T written by its creator): T's live members read it, T's
# admins change it; creating it grants nothing, and no parent or sub-team
# reaches it.
ROLES = rule(view={"creator", "admin", "member"}, edit={"admin"})
# user_teams (the creator's own membership of T): read like a team record;
# its holder may edit (non-authority fields; see TestOwnMembership) and
# delete it (leave), as may T's admins. Sharing it is the admins' alone.
USER_TEAMS = rule(
    view=TEAM_VIEWERS,
    edit={"creator", "admin"},
    delete={"creator", "admin"},
    share={"admin"},
)
# SF Logic's rules (improve/logic, landing as a19f84c0).
PENDING_SF_LOGIC = "pending SF Logic a19f84c0"
# teams (T, written by the creator): its viewers, and a pending invitee (to
# see what they are accepting; Zephyrex Server); the creator and T's admins
# change it.
TEAMS = rule(view=TEAM_VIEWERS | {"invitee"}, edit={"creator", "admin"})
# invitations (the invitee's pending invitation to T, written by the
# creator): T's viewers and the invitee read it; the creator and T's admins
# change it, not the invitee.
INVITATIONS = rule(view=TEAM_VIEWERS | {"invitee"}, edit={"creator", "admin"})
# invitees (the invitee's row): T's admins, the invitation's creator and the
# user it names read it; the admins and the creator change it.
INVITEES = rule(view={"creator", "admin", "invitee"}, edit={"creator", "admin"})

# The tables whose record is part of the world (the matrix never deletes
# it through a manager) and those whose manager's EDIT is asked elsewhere.
WORLD_TABLES = frozenset({"users", "teams", "user_teams", "invitations", "invitees"})
# user_teams: TestOwnMembership. invitations: every field its Update takes
# (code, max_uses, expires_at) is one an invitation's reach rests on.
EDIT_ASKED_ELSEWHERE = frozenset({"user_teams", "invitations"})
# Manager cells that cannot be asked, and why.
MANAGER_NOT_ASKED: Dict[Tuple[str, str], str] = {
    **{
        (table, "EDIT"): "its Update takes no field that grants nothing"
        for table in (
            "failed_login_attempts",
            "invitees",
            "permissions",
            "provider_extension_abilities",
            "provider_extensions",
            "provider_instance_extension_abilities",
            "rotation_provider_instances",
            "user_credentials",
        )
    },
    ("failed_login_attempts", "DELETE"): "its manager has no delete",
    ("sessions", "EDIT"): "its only text field (pending_state) is a choice",
}

# Every governed table of the core test server, and its rule. A new table
# fails TestCoverage until it is declared here.
EXPECTED: Dict[str, Rule] = {
    "users": USERS,
    "teams": TEAMS,
    "roles": ROLES,
    "user_teams": USER_TEAMS,
    "invitations": INVITATIONS,
    "invitees": INVITEES,
    # Catalogs SYSTEM seeds and shares (shared_when_system). The record here
    # is one a user wrote, which is theirs alone; SYSTEM's own rows are not
    # asked here.
    "abilities": OWN_RECORD,
    "extensions": OWN_RECORD,
    "provider_extension_abilities": OWN_RECORD,
    "provider_extensions": OWN_RECORD,
    "providers": OWN_RECORD,
    "rate_limit_policies": OWN_RECORD,
    # A user's own rows, in no team.
    "failed_login_attempts": OWN_RECORD,
    "sessions": OWN_RECORD,
    "user_credentials": OWN_RECORD,
    "user_recovery_questions": OWN_RECORD,
    # Records in a team.
    "metadata": TEAM_RECORD,
    "permissions": TEAM_RECORD,
    "provider_instances": TEAM_RECORD,
    "rotations": TEAM_RECORD,
    # Records that inherit their parent's access (permission_references),
    # under a parent placed as a team record: the parent's rule.
    "provider_instance_extension_abilities": TEAM_RECORD,  # provider_instances
    "provider_instance_settings": TEAM_RECORD,  # provider_instances
    "provider_instance_usages": TEAM_RECORD,  # provider_instances
    "rotation_provider_instances": TEAM_RECORD,  # rotations
}

# The findings (Zephyrex Server's numbering, 2026-12-08), each owned by
# the model's owner; StaticPermissions' are SF Logic's. "Fixed at" names a
# commit not yet on main whose run turns the cells green.
FINDING_TEXT: Dict[int, str] = {
    1: "HIGH: a pending invitation grants EDIT, DELETE and SHARE on the team "
    "and its invitations (the view-set CTE counts invitations at every "
    "level); fixed at SF Logic 3c3315fa",
    2: "HIGH: plain and sub-team members EDIT, DELETE and SHARE the team and "
    "its invitations; fixed at SF Logic 3c3315fa",
    3: "MEDIUM: the invitee EDITs, DELETEs and SHAREs their own invitees row "
    "(user_id ownership); fixed at SF Logic 3c3315fa",
    4: "MEDIUM: check_permission refuses every server-written membership "
    "the filter grants (its ROOT-created branch has no memberships "
    "exemption); to fix together with 7",
    5: "MEDIUM: T's admins reach no invitees row (the filter's branch named "
    "'Invitees'); fixed at SF Logic 3c3315fa",
    6: "MEDIUM: a pending invitee VIEWs the team's records and memberships "
    "(the view-set CTE counts invitations for record VIEW); the team row "
    "alone is theirs to view",
    7: "LOW: a membership's holder SHAREs it (user_id ownership); admins only",
    8: "MEDIUM: the delete path refuses T's admins DELETE on T's records "
    "('Only the creator can delete this record'); the rule (Zephyrex "
    "Server, 2026-12-08) is the filter's: a team's admins soft-delete its "
    "records, creator-only stays for records in no team; SF Data's "
    "(AbstractDatabaseEntity.delete)",
}

# Cells that disagree on main today, by finding: table-path-level-actor.
FINDING_CELLS = {
    1: (
        "invitations-check-DELETE-invitee",
        "invitations-check-EDIT-invitee",
        "invitations-check-SHARE-invitee",
        "invitations-filter-DELETE-invitee",
        "invitations-filter-EDIT-invitee",
        "invitations-filter-SHARE-invitee",
        "teams-check-DELETE-invitee",
        "teams-check-EDIT-invitee",
        "teams-check-SHARE-invitee",
        "teams-filter-DELETE-invitee",
        "teams-filter-EDIT-invitee",
        "teams-filter-SHARE-invitee",
    ),
    2: (
        "invitations-check-DELETE-member",
        "invitations-check-DELETE-sub_member",
        "invitations-check-EDIT-member",
        "invitations-check-EDIT-sub_member",
        "invitations-check-SHARE-member",
        "invitations-check-SHARE-sub_member",
        "invitations-filter-DELETE-member",
        "invitations-filter-DELETE-sub_member",
        "invitations-filter-EDIT-member",
        "invitations-filter-EDIT-sub_member",
        "invitations-filter-SHARE-member",
        "invitations-filter-SHARE-sub_member",
        "teams-check-DELETE-member",
        "teams-check-DELETE-sub_member",
        "teams-check-EDIT-member",
        "teams-check-EDIT-sub_member",
        "teams-check-SHARE-member",
        "teams-check-SHARE-sub_member",
        "teams-filter-DELETE-member",
        "teams-filter-DELETE-sub_member",
        "teams-filter-EDIT-member",
        "teams-filter-EDIT-sub_member",
        "teams-filter-SHARE-member",
        "teams-filter-SHARE-sub_member",
        "teams-manager-EDIT-member",
    ),
    3: (
        "invitees-check-DELETE-invitee",
        "invitees-check-EDIT-invitee",
        "invitees-check-SHARE-invitee",
        "invitees-filter-DELETE-invitee",
        "invitees-filter-EDIT-invitee",
        "invitees-filter-SHARE-invitee",
    ),
    4: (
        "user_teams-check-DELETE-admin",
        "user_teams-check-DELETE-creator",
        "user_teams-check-EDIT-admin",
        "user_teams-check-EDIT-creator",
        "user_teams-check-SHARE-admin",
        "user_teams-check-VIEW-admin",
        "user_teams-check-VIEW-creator",
        "user_teams-check-VIEW-member",
        "user_teams-check-VIEW-sub_member",
    ),
    5: (
        "invitees-check-DELETE-admin",
        "invitees-check-EDIT-admin",
        "invitees-check-SHARE-admin",
        "invitees-check-VIEW-admin",
        "invitees-filter-DELETE-admin",
        "invitees-filter-EDIT-admin",
        "invitees-filter-SHARE-admin",
        "invitees-filter-VIEW-admin",
        "invitees-manager-VIEW-admin",
    ),
    6: (
        "metadata-check-VIEW-invitee",
        "metadata-filter-VIEW-invitee",
        "metadata-manager-VIEW-invitee",
        "permissions-check-VIEW-invitee",
        "permissions-filter-VIEW-invitee",
        "permissions-manager-VIEW-invitee",
        "provider_instance_extension_abilities-check-VIEW-invitee",
        "provider_instance_extension_abilities-filter-VIEW-invitee",
        "provider_instance_extension_abilities-manager-VIEW-invitee",
        "provider_instance_settings-check-VIEW-invitee",
        "provider_instance_settings-filter-VIEW-invitee",
        "provider_instance_settings-manager-VIEW-invitee",
        "provider_instance_usages-check-VIEW-invitee",
        "provider_instance_usages-filter-VIEW-invitee",
        "provider_instance_usages-manager-VIEW-invitee",
        "provider_instances-check-VIEW-invitee",
        "provider_instances-filter-VIEW-invitee",
        "provider_instances-manager-VIEW-invitee",
        "rotation_provider_instances-check-VIEW-invitee",
        "rotation_provider_instances-filter-VIEW-invitee",
        "rotation_provider_instances-manager-VIEW-invitee",
        "rotations-check-VIEW-invitee",
        "rotations-filter-VIEW-invitee",
        "rotations-manager-VIEW-invitee",
        "teams_parent-check-VIEW-invitee",
        "teams_parent-filter-VIEW-invitee",
        "teams_parent-manager-VIEW-invitee",
        "user_teams-filter-VIEW-invitee",
        "user_teams-manager-VIEW-invitee",
    ),
    7: ("user_teams-filter-SHARE-creator",),
    8: (
        "metadata-manager-DELETE-admin",
        "permissions-manager-DELETE-admin",
        "provider_instance_extension_abilities-manager-DELETE-admin",
        "provider_instance_settings-manager-DELETE-admin",
        "provider_instance_usages-manager-DELETE-admin",
        "provider_instances-manager-DELETE-admin",
        "roles-manager-DELETE-admin",
        "rotation_provider_instances-manager-DELETE-admin",
        "rotations-manager-DELETE-admin",
    ),
}


def _cell(cell: str) -> Tuple[str, str, str, str]:
    table, path, level, actor = cell.split("-")
    return table, path, level, actor


FINDINGS: Dict[Tuple[str, str, str, str], str] = {
    _cell(cell): f"finding {number}: {FINDING_TEXT[number]}"
    for number, listed in FINDING_CELLS.items()
    for cell in listed
}


def _cells() -> List[Any]:
    cells = []
    for table, expected in sorted(EXPECTED.items()):
        for path in ("filter", "check", "manager"):
            for level in LEVELS:
                if path == "manager":
                    if level == "SHARE":
                        continue
                    if level == "DELETE" and table in WORLD_TABLES:
                        continue
                    if level == "EDIT" and table in EDIT_ASKED_ELSEWHERE:
                        continue
                    if (table, level) in MANAGER_NOT_ASKED:
                        continue
                for actor in ACTORS:
                    want = GRANTED if actor in expected[level] else REFUSED
                    reason = FINDINGS.get((table, path, level, actor))
                    marks = (
                        [pytest.mark.xfail(strict=True, reason=reason)]
                        if reason
                        else []
                    )
                    cells.append(
                        pytest.param(
                            table,
                            path,
                            level,
                            actor,
                            want,
                            id=f"{table}-{path}-{level}-{actor}",
                            marks=marks,
                        )
                    )
    return cells


@pytest.fixture(scope="module")
def world(server, model_registry):
    return build_world(server, model_registry)


@pytest.fixture(scope="module")
def records(world):
    """One record per table, written on first use."""
    made: Dict[str, str] = {}

    def record(table: str) -> str:
        if table not in made:
            made[table] = record_for(world, table)
        return made[table]

    return record


@pytest.fixture(scope="module")
def managers(world):
    return managers_by_table(world)


class TestCoverage:
    def test_every_governed_table_is_declared(self, world):
        tables = world.factory.classes()
        live = {name for name, db_cls in tables.items() if governed(db_cls)}
        missing = sorted(live - set(EXPECTED))
        extra = sorted(set(EXPECTED) - live)
        assert not missing and not extra, (
            "undeclared: "
            + "; ".join(f"{t} ({shape(tables[t])})" for t in missing)
            + f" | declared but not governed here: {extra}"
        )

    def test_the_pending_invitee_is_in_the_world(self, world):
        """The eighth actor needs auth_invitations: without it the invitee
        holds no invitation and its cells prove nothing."""
        assert world.invitation is not None, "auth_invitations is not loaded"


@pytest.mark.parametrize("table, path, level, actor, want", _cells())
def test_cell(world, records, managers, table, path, level, actor, want):
    if path == "filter":
        got = ask_filter(world, table, records(table), actor, level)
    elif path == "check":
        got = ask_check(world, table, records(table), actor, level)
    else:
        manager = managers.get(table)
        if manager is None:
            pytest.skip(f"{table} has no manager")
        record = fresh_record(world, table) if level == "DELETE" else records(table)
        got = ask_manager(world, manager, table, record, actor, level)
    assert got == want, f"{actor} {level} {table} via {path}: {got}, declared {want}"


# Who views T's parent team P: members of P and of every team below it
# (their reach walks up); a pending invitee to T sees T alone (Zephyrex
# Server), not the teams above it.
PARENT_TEAM_VIEWERS = frozenset(
    {"creator", "admin", "member", "sub_member", "parent_member", "root"}
)


def _parent_team_cells() -> List[Any]:
    cells = []
    for path in ("filter", "check", "manager"):
        for actor in ACTORS:
            cell = f"teams_parent-{path}-VIEW-{actor}"
            reason = FINDINGS.get(_cell(cell))
            cells.append(
                pytest.param(
                    path,
                    actor,
                    GRANTED if actor in PARENT_TEAM_VIEWERS else REFUSED,
                    id=cell,
                    marks=(
                        [pytest.mark.xfail(strict=True, reason=reason)]
                        if reason
                        else []
                    ),
                )
            )
    return cells


@pytest.mark.parametrize("path, actor, want", _parent_team_cells())
def test_parent_team_view(world, managers, path, actor, want):
    record = world.parent_team
    if path == "filter":
        got = ask_filter(world, "teams", record, actor, "VIEW")
    elif path == "check":
        got = ask_check(world, "teams", record, actor, "VIEW")
    else:
        got = ask_manager(world, managers["teams"], "teams", record, actor, "VIEW")
    assert got == want, f"{actor} VIEW of T's parent via {path}: {got}, declared {want}"


class TestOwnMembership:
    """Zephyrex Server's ruling on user_teams: a member may leave (delete
    their own membership), except a team's last admin; nobody changes the
    fields a membership's authority rests on through their own row."""

    def _team(self, world) -> Tuple[str, str, str, Any]:
        """A fresh team with one admin and one plain member, and the
        membership manager."""
        from zephyrex.logic.BLL_Auth import UserTeamManager

        factory, root = world.factory, env("ROOT_ID")
        admin, member = world.ids["admin"], world.ids["member"]
        team = factory.write(
            "teams",
            {"name": "pm own", "parent_id": None, "created_by_user_id": admin},
            admin,
            None,
        )
        rows = {}
        for user, role in ((admin, "ADMIN_ROLE_ID"), (member, "USER_ROLE_ID")):
            rows[user] = factory.write(
                "user_teams",
                {
                    "user_id": user,
                    "team_id": team,
                    "role_id": env(role),
                    "enabled": True,
                    "created_by_user_id": root,
                },
                root,
                team,
            )
        return team, rows[admin], rows[member], UserTeamManager

    def _row(self, world, row_id: str) -> Any:
        session = world.session()
        try:
            db_cls = world.factory.classes()["user_teams"]
            return session.query(db_cls).filter(db_cls.id == row_id).one_or_none()
        finally:
            session.close()

    def test_a_member_may_leave(self, world):
        _, _, mine, manager = self._team(world)
        member = world.ids["member"]
        manager(requester_id=member, model_registry=world.model_registry).delete(
            id=mine
        )
        left = self._row(world, mine)
        assert left is None or left.deleted_at is not None

    def test_the_last_admin_may_not_leave(self, world):
        _, mine, _, manager = self._team(world)
        admin = world.ids["admin"]
        with pytest.raises(HTTPException) as refused:
            manager(requester_id=admin, model_registry=world.model_registry).delete(
                id=mine
            )
        assert refused.value.status_code == 409
        assert self._row(world, mine).deleted_at is None

    @pytest.mark.parametrize("field", ["role_id", "team_id", "user_id"])
    def test_a_member_may_not_change_an_authority_field_of_their_own(
        self, world, field
    ):
        team, _, mine, manager = self._team(world)
        member = world.ids["member"]
        new = {
            "role_id": env("ADMIN_ROLE_ID"),
            "team_id": world.team,
            "user_id": world.ids["outsider"],
        }[field]
        before = getattr(self._row(world, mine), field)
        with pytest.raises(HTTPException) as refused:
            manager(requester_id=member, model_registry=world.model_registry).update(
                mine, **{field: new}
            )
        assert refused.value.status_code in (403, 404, 422)
        assert getattr(self._row(world, mine), field) == before

    @pytest.mark.parametrize("field", ["team_id", "user_id"])
    def test_an_admin_may_not_move_a_membership(self, world, field):
        """A membership's team and holder are what it is: an admin changes
        its role, never which team or user it makes a member."""
        _, _, theirs, manager = self._team(world)
        admin = world.ids["admin"]
        new = {"team_id": world.team, "user_id": world.ids["outsider"]}[field]
        before = getattr(self._row(world, theirs), field)
        try:
            manager(requester_id=admin, model_registry=world.model_registry).update(
                theirs, **{field: new}
            )
        except HTTPException:
            pass
        assert getattr(self._row(world, theirs), field) == before

    def _member_of_fresh_team(self, server, world) -> Tuple[Any, str]:
        """A new user (with a token) holding a plain membership of a fresh
        team that has an admin, and that membership's id."""
        from zephyrex.testing.factories import create_user

        user = create_user(server)
        factory, root = world.factory, env("ROOT_ID")
        team = factory.write(
            "teams",
            {"name": "pm self", "parent_id": None, "created_by_user_id": root},
            root,
            None,
        )
        rows = {}
        for holder, role in (
            (world.ids["admin"], "ADMIN_ROLE_ID"),
            (user.id, "USER_ROLE_ID"),
        ):
            rows[holder] = factory.write(
                "user_teams",
                {
                    "user_id": holder,
                    "team_id": team,
                    "role_id": env(role),
                    "enabled": True,
                    "created_by_user_id": root,
                },
                root,
                team,
            )
        return user, rows[user.id]

    def test_batch_update_cannot_promote_oneself(self, server, world):
        """Zephyrex Server: the manager's own-row guard holds only if every
        write path reaches update(). batch_update is one."""
        from zephyrex.logic.BLL_Auth import UserTeamManager

        user, mine = self._member_of_fresh_team(server, world)
        manager = UserTeamManager(
            requester_id=user.id, model_registry=world.model_registry
        )
        try:
            manager.batch_update([{"id": mine, "role_id": env("ADMIN_ROLE_ID")}])
        except HTTPException:
            pass
        assert self._row(world, mine).role_id == env("USER_ROLE_ID")

    def test_a_graphql_mutation_cannot_promote_oneself(self, server, world):
        """The GraphQL update mutation, as the member holding the row."""
        import re

        user, mine = self._member_of_fresh_team(server, world)
        schema = str(server.app.state.model_registry.gql)
        found = re.search(r"\b(update\w*UserTeam\w*)\(", schema)
        assert found is not None, "user_teams exposes no GraphQL update mutation"
        response = server.post(
            "/graphql",
            json={
                "query": 'mutation { %s(id: "%s", input: {roleId: "%s"}) { id } }'
                % (found.group(1), mine, env("ADMIN_ROLE_ID"))
            },
            headers={"Authorization": f"Bearer {user.jwt}"},
        )
        assert response.status_code == 200, response.text
        assert response.json().get("errors"), response.json()
        assert self._row(world, mine).role_id == env("USER_ROLE_ID")
