# SPDX-License-Identifier: AGPL-3.0-or-later
"""An explicit no beats every grant, in the list filter and the single
check alike, and binds neither the record's owner nor its team's admins
(qq #813). On a real database, over HTTP where a person would."""

import contextvars
import time
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Dict, Optional

import pytest
import sqlalchemy as sa
from fastapi import HTTPException
from sqlalchemy import and_, exists

from zephyrex.database import StaticPermissions as SP
from zephyrex.database.Permission_filter_rewrite_test import _insert
from zephyrex.database.StaticPermissions import PermissionResult, PermissionType
from zephyrex.extensions.acl_rbac.BLL_ACL import (
    AccessDenialManager,
    AccessDenialModel,
    PermissionManager,
    PermissionModel,
)
from zephyrex.lib.Environment import env
from zephyrex.logic.BLL_Providers import (
    ProviderInstanceModel,
    ProviderInstanceSettingModel,
    ProviderModel,
    RotationManager,
    RotationModel,
)
from zephyrex.testing.factories import (
    add_user_to_team,
    create_role,
    create_team,
    create_user,
    if_match_of,
)
from zephyrex.testing.QueryProbes import (
    ProbeContext,
    assert_probes_flat,
    iter_custom_routes,
)

DENIALS = "/v1/access-denial"
ROTATIONS = "/v1/rotation"
LEVELS = tuple(PermissionType)


def auth(user: Any) -> Dict[str, str]:
    return {"Authorization": f"Bearer {user.jwt}"}


@pytest.fixture
def world(server: Any, model_registry: Any) -> Any:
    """A team's rotation its ``owner`` made; the team's ``admin`` and
    ``member``, a member of its sub-team (``below``), and ``sharer`` and
    ``editor``, who hold grants on it and are in the team too."""
    names = ("owner", "admin", "member", "below", "sharer", "editor", "stranger")
    people = {name: create_user(server) for name in names}
    team = create_team(server, people["owner"].id, name=f"no {uuid.uuid4().hex[:8]}")
    child = create_team(
        server,
        people["owner"].id,
        name=f"no {uuid.uuid4().hex[:8]}",
        parent_id=team.id,
    )
    for name in ("member", "sharer", "editor"):
        add_user_to_team(server, people[name].id, team.id, env("USER_ROLE_ID"))
    add_user_to_team(server, people["admin"].id, team.id, env("ADMIN_ROLE_ID"))
    add_user_to_team(server, people["below"].id, child.id, env("USER_ROLE_ID"))
    rotation = RotationManager(
        requester_id=people["owner"].id, model_registry=model_registry
    ).create(name=f"no {uuid.uuid4().hex}", team_id=team.id)
    grants = PermissionManager(
        requester_id=people["owner"].id, model_registry=model_registry
    )
    for name, flags in (
        ("sharer", ("can_view", "can_edit", "can_share")),
        ("editor", ("can_view", "can_edit")),
    ):
        grants.create(
            resource_type="rotations",
            resource_id=rotation.id,
            user_id=people[name].id,
            **{flag: True for flag in flags},
        )
    return SimpleNamespace(
        server=server,
        registry=model_registry,
        team=team,
        child=child,
        rotation=rotation,
        **people,
    )


def reaches(
    world: Any,
    user: Any,
    level: PermissionType = PermissionType.VIEW,
    model: Any = RotationModel,
    record_id: Optional[str] = None,
) -> bool:
    """Whether ``user`` reaches the record at ``level``: the list filter and
    the single check must say the same, in a request (who is denied what is
    resolved once) as out of one (each statement reads it)."""
    outside = _reaches(world, user, level, model, record_id)
    with SP.team_reach_scope():
        assert _reaches(world, user, level, model, record_id) == outside
    return outside


def _reaches(
    world: Any, user: Any, level: PermissionType, model: Any, record_id: Optional[str]
) -> bool:
    base = world.registry.DB.manager.Base
    record_id = record_id or world.rotation.id
    db_cls = model.DB(base)
    session = world.registry.DB.session()
    try:
        condition = SP.generate_permission_filter(user.id, db_cls, session, base, level)
        listed = bool(
            session.query(
                exists().where(and_(db_cls.id == record_id, condition))
            ).scalar()
        )
        answer, _ = SP.check_permission(
            user.id, db_cls, record_id, session, base, level
        )
    finally:
        session.close()
    assert answer != PermissionResult.ERROR
    assert (answer == PermissionResult.GRANTED) == listed, (user.id, level, answer)
    return listed


def deny(world: Any, by: Any, expected: int = 200, **fields: Any) -> Any:
    body = {
        "resource_type": "rotations",
        "resource_id": world.rotation.id,
        "deny_view": True,
        **fields,
    }
    response = world.server.post(DENIALS, json=body, headers=auth(by))
    if expected == 200:
        assert response.status_code < 300, response.text
    else:
        assert response.status_code == expected, response.text
    return response.json()


def remove(world: Any, by: Any, denial: Dict[str, Any]) -> Any:
    return world.server.delete(
        f"{DENIALS}/{denial['id']}",
        headers={**auth(by), **if_match_of(denial)},
    )


class TestWhatItCloses:
    def test_a_no_to_view_is_a_no_to_everything(self, world):
        assert reaches(world, world.editor, PermissionType.EDIT)
        deny(world, world.owner, user_id=world.editor.id)
        for level in LEVELS:
            assert not reaches(world, world.editor, level), level

    def test_a_no_to_edit_leaves_the_rest(self, world):
        deny(
            world, world.owner, user_id=world.sharer.id, deny_view=False, deny_edit=True
        )
        assert not reaches(world, world.sharer, PermissionType.EDIT)
        assert reaches(world, world.sharer)
        assert reaches(world, world.sharer, PermissionType.SHARE)

    def test_it_beats_a_grant_made_later(self, world, model_registry):
        deny(world, world.owner, user_id=world.member.id)
        PermissionManager(
            requester_id=world.owner.id, model_registry=model_registry
        ).create(
            resource_type="rotations",
            resource_id=world.rotation.id,
            user_id=world.member.id,
            can_view=True,
        )
        assert not reaches(world, world.member)

    def test_the_record_answers_as_one_that_is_not_there(self, world):
        path = f"{ROTATIONS}/{world.rotation.id}"
        assert world.server.get(path, headers=auth(world.member)).status_code == 200
        deny(world, world.owner, user_id=world.member.id)
        hidden = world.server.get(path, headers=auth(world.member))
        nothing = str(uuid.uuid4())
        absent = world.server.get(f"{ROTATIONS}/{nothing}", headers=auth(world.member))
        assert hidden.status_code == absent.status_code == 404
        assert hidden.text.replace(world.rotation.id, "ID") == absent.text.replace(
            nothing, "ID"
        )

    def test_the_next_list_in_the_same_process_obeys(self, world):
        """A cached filter must not remember who was allowed before."""

        def listed() -> bool:
            found = world.server.get(ROTATIONS, headers=auth(world.member))
            assert found.status_code == 200, found.text
            return world.rotation.id in found.text

        assert listed() and reaches(world, world.member)
        denial = deny(world, world.owner, user_id=world.member.id)
        assert not listed() and not reaches(world, world.member)
        assert remove(world, world.owner, denial).status_code == 200
        assert listed() and reaches(world, world.member)

    def test_one_made_in_the_request_holds_from_its_next_statement(self, world):
        rotation = (PermissionType.VIEW, RotationModel, None)
        with SP.team_reach_scope():
            assert _reaches(world, world.member, *rotation)
            denial = deny(world, world.owner, user_id=world.member.id)
            assert not _reaches(world, world.member, *rotation)
            assert remove(world, world.owner, denial).status_code == 200
            assert _reaches(world, world.member, *rotation)

    def test_one_made_elsewhere_holds_in_a_request_already_running(
        self, world, monkeypatch
    ):
        """Once what the request resolved has run out, as a team membership
        does; its own writes are not what corrects it here."""
        rotation = (PermissionType.VIEW, RotationModel, None)
        with SP.team_reach_scope():
            assert _reaches(world, world.member, *rotation)
            contextvars.Context().run(deny, world, world.owner, user_id=world.member.id)
            monkeypatch.setattr(SP, "TEAM_REACH_TTL_SECONDS", 0.0)
            assert not _reaches(world, world.member, *rotation)

    def test_the_first_no_of_all_holds_at_once(self, world, model_registry):
        """The process remembers that there are none: making one, here or in
        a request of its own, corrects it."""
        base = model_registry.DB.manager.Base
        table = AccessDenialModel.DB(base).__table__
        with model_registry.DB.manager.engine.begin() as conn:
            conn.execute(sa.delete(table))
        assert reaches(world, world.member)
        assert frozenset() in [named for _, named in SP._denials_seen.values()]
        denial = deny(world, world.owner, user_id=world.member.id)
        assert not reaches(world, world.member)
        assert remove(world, world.owner, denial).status_code == 200
        assert reaches(world, world.member)

    def test_a_process_that_knew_of_none_learns_of_one(self, world, monkeypatch):
        """One made by another process: nothing here hears of the write."""
        assert reaches(world, world.member)
        deny(world, world.owner, user_id=world.member.id)
        engine = world.registry.DB.manager.engine
        SP._denials_seen[engine] = (time.monotonic(), frozenset())
        monkeypatch.setattr(SP, "DENIALS_SEEN_TTL_SECONDS", 0.0)
        assert not reaches(world, world.member)

    def test_only_those_a_no_may_name_are_looked_up(self, world, monkeypatch):
        """By themselves, their team or their role in it; and everyone once
        there are too many names to remember."""
        base = world.registry.DB.manager.Base
        looked_up = []
        real = SP._denial_names

        def names(denial_db_cls, user_id, *rest):
            looked_up.append(user_id)
            return real(denial_db_cls, user_id, *rest)

        def reached(who) -> bool:
            looked_up.clear()
            session = world.registry.DB.session()
            try:
                with SP.team_reach_scope():
                    denials = SP._team_reach(who.id, session, base).denials
            finally:
                session.close()
            return bool(denials)

        for whom in (
            {"user_id": world.member.id},
            {"team_id": world.team.id},
            {"team_id": world.team.id, "role_id": env("USER_ROLE_ID")},
        ):
            denial = deny(world, world.owner, **whom)
            with monkeypatch.context() as counted:
                counted.setattr(SP, "_denial_names", names)
                assert reached(world.member), whom
                assert looked_up == [world.member.id]
                assert not reached(world.stranger)
                assert looked_up == []
                counted.setattr(SP, "MAX_DENIED_SUBJECTS", 0)
                counted.setattr(SP, "DENIALS_SEEN_TTL_SECONDS", 0.0)
                assert not reached(world.stranger)
                assert looked_up == [world.stranger.id]
            assert remove(world, world.owner, denial).status_code == 200

    def test_more_than_a_request_carries_still_hold(self, world, monkeypatch):
        monkeypatch.setattr(SP, "MAX_RESOLVED_DENIALS", 0)
        deny(world, world.owner, user_id=world.member.id)
        assert not reaches(world, world.member)
        assert reaches(world, world.editor)

    def test_a_statement_of_someone_nobody_denies_reads_no_denials(self, world):
        deny(world, world.owner, user_id=world.member.id)
        base = world.registry.DB.manager.Base
        session = world.registry.DB.session()
        try:
            with SP.team_reach_scope():
                named, unnamed = (
                    str(
                        SP.generate_permission_filter(
                            user.id, RotationModel.DB(base), session, base
                        )
                    )
                    for user in (world.member, world.editor)
                )
        finally:
            session.close()
        assert "access_denials" not in named + unnamed
        assert "NOT IN" in named and "NOT IN" not in unnamed

    def test_an_expired_one_stops_holding(self, world, model_registry):
        denial = deny(
            world,
            world.owner,
            user_id=world.member.id,
            expires_at=(datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
        )
        assert not reaches(world, world.member)
        table = AccessDenialModel.DB(model_registry.DB.manager.Base).__table__
        with model_registry.DB.manager.engine.begin() as conn:
            conn.execute(
                sa.update(table)
                .where(table.c.id == denial["id"])
                .values(expires_at=datetime.now(timezone.utc) - timedelta(hours=1))
            )
        assert reaches(world, world.member)

    def test_a_check_that_cannot_read_the_denials_grants_nothing(
        self, world, monkeypatch
    ):
        def broken(*_: Any, **__: Any) -> Any:
            raise RuntimeError("no such table: access_denials")

        monkeypatch.setattr(SP, "_denials_kept", broken)
        base = world.registry.DB.manager.Base
        SP.clear_permission_filter_cache(base)
        session = world.registry.DB.session()
        try:
            answer, _ = SP.check_permission(
                world.member.id,
                RotationModel.DB(base),
                world.rotation.id,
                session,
                base,
                PermissionType.VIEW,
            )
        finally:
            session.close()
        assert answer == PermissionResult.ERROR


class TestWhomItNames:
    def test_a_team_and_those_below_it_but_not_who_runs_the_record(self, world):
        deny(world, world.owner, team_id=world.team.id)
        assert not reaches(world, world.member)
        assert not reaches(world, world.below)
        assert not reaches(world, world.editor)
        for unbound in (world.owner, world.admin):
            for level in (PermissionType.VIEW, PermissionType.EDIT):
                assert reaches(world, unbound, level)

    def test_a_role_of_a_team_alone(self, world, server):
        role = create_role(
            server, world.owner.id, world.team.id, name=f"no_{uuid.uuid4().hex[:8]}"
        )
        holder = create_user(server)
        add_user_to_team(server, holder.id, world.team.id, role.id)
        assert reaches(world, holder)
        deny(world, world.owner, team_id=world.team.id, role_id=role.id)
        assert not reaches(world, holder)
        assert reaches(world, world.member)

    def test_the_owner_and_the_teams_admins_cannot_be_named(self, world):
        deny(world, world.sharer, expected=422, user_id=world.owner.id)
        deny(world, world.sharer, expected=422, user_id=world.admin.id)
        deny(world, world.sharer, expected=422, user_id=world.sharer.id)

    def test_a_maker_is_not_shut_out_with_their_team(self, world):
        """They could not undo it: whom a denial binds never removes it."""
        everyone = {"team_id": world.team.id}
        deny(world, world.sharer, expected=422, **everyone)
        deny(
            world,
            world.sharer,
            expected=422,
            role_id=env("USER_ROLE_ID"),
            **everyone,
        )
        assert reaches(world, world.sharer)
        # A role they do not hold, and an admin no denial binds, may.
        deny(world, world.sharer, role_id=env("ADMIN_ROLE_ID"), **everyone)
        deny(world, world.admin, **everyone)
        assert not reaches(world, world.member)
        assert reaches(world, world.admin)

    def test_it_names_one_of_a_user_or_a_team_and_something(self, world):
        member, team = world.member.id, world.team.id
        deny(world, world.owner, expected=422)
        deny(world, world.owner, expected=422, user_id=member, team_id=team)
        deny(world, world.owner, expected=422, user_id=member, deny_view=False)
        role = env("USER_ROLE_ID")
        deny(world, world.owner, expected=422, user_id=member, role_id=role)

    def test_someone_the_maker_cannot_see_is_not_found(self, world):
        deny(world, world.owner, expected=404, user_id=world.stranger.id)


class TestWhoMayMakeOne:
    def test_it_takes_share_on_the_record(self, world):
        deny(world, world.editor, expected=403, user_id=world.member.id)
        deny(world, world.stranger, expected=404, user_id=world.stranger.id)
        deny(world, world.sharer, user_id=world.member.id)
        assert not reaches(world, world.member)

    def test_whom_it_binds_cannot_remove_it(self, world):
        denial = deny(
            world, world.owner, user_id=world.sharer.id, deny_view=False, deny_edit=True
        )
        assert remove(world, world.sharer, denial).status_code == 403
        assert remove(world, world.editor, denial).status_code == 403
        assert remove(world, world.stranger, denial).status_code == 404
        assert not reaches(world, world.sharer, PermissionType.EDIT)
        assert remove(world, world.admin, denial).status_code == 200
        assert reaches(world, world.sharer, PermissionType.EDIT)

    def test_a_template_everyone_may_share_is_the_servers_to_deny(
        self, world, model_registry
    ):
        """Everyone holds SHARE on what the template account wrote: that must
        not let anyone keep anyone else from it."""
        base = model_registry.DB.manager.Base
        engine = model_registry.DB.manager.engine
        template = _insert(
            engine,
            RotationModel.DB(base).__table__,
            name=f"no {uuid.uuid4().hex}",
            created_by_user_id=env("TEMPLATE_ID"),
        )
        deny(
            world,
            world.owner,
            expected=403,
            user_id=world.member.id,
            resource_id=template,
        )

        def seen() -> bool:
            return reaches(world, world.member, record_id=template)

        assert seen()
        AccessDenialManager.as_root(model_registry).create(
            resource_type="rotations",
            resource_id=template,
            user_id=world.member.id,
            deny_view=True,
        )
        assert not seen()

    @pytest.mark.parametrize(
        "table",
        [
            "users",
            "teams",
            "roles",
            "permissions",
            "access_denials",
            "provider_instance_settings",
            "no_such_table",
        ],
    )
    def test_what_has_a_rule_of_its_own_cannot_be_denied(self, world, table):
        deny(
            world,
            world.owner,
            expected=422,
            user_id=world.member.id,
            resource_type=table,
        )

    def test_the_table_is_closed_and_the_list_is_for_who_may_share(
        self, world, model_registry
    ):
        denial = deny(world, world.sharer, user_id=world.member.id)
        path = f"{DENIALS}/rotations/{world.rotation.id}"
        found = world.server.get(path, headers=auth(world.owner))
        assert [d["id"] for d in found.json()["denials"]] == [denial["id"]]
        assert denial["denied_by_user_id"] == world.sharer.id
        assert world.server.get(path, headers=auth(world.member)).status_code == 404
        assert world.server.get(path, headers=auth(world.editor)).status_code == 403
        for user in (world.sharer, world.member, world.owner):
            mine = AccessDenialManager(
                requester_id=user.id, model_registry=model_registry
            )
            assert mine.list() == []
            with pytest.raises(HTTPException) as refused:
                mine.get(id=denial["id"])
            assert refused.value.status_code == 404


class TestRecordsThatInherit:
    def test_a_child_follows_its_parents_no(self, world, model_registry):
        """Its author, and someone granted the child itself, are kept out of
        it with the parent."""
        base = model_registry.DB.manager.Base
        engine = model_registry.DB.manager.engine

        def insert(model: Any, **fields: Any) -> str:
            return _insert(engine, model.DB(base).__table__, **fields)

        instance = insert(
            ProviderInstanceModel,
            name=f"no {uuid.uuid4().hex[:8]}",
            provider_id=insert(
                ProviderModel,
                name=f"no {uuid.uuid4().hex[:8]}",
                created_by_user_id=env("SYSTEM_ID"),
            ),
            team_id=world.team.id,
            created_by_user_id=world.owner.id,
        )
        setting = insert(
            ProviderInstanceSettingModel,
            provider_instance_id=instance,
            key=f"no_{uuid.uuid4().hex[:8]}",
            value="v",
            created_by_user_id=world.member.id,
        )
        insert(
            PermissionModel,
            resource_type="provider_instance_settings",
            resource_id=setting,
            user_id=world.stranger.id,
            created_by_user_id=world.owner.id,
            **{level.value: True for level in LEVELS},
        )

        def sees(user: Any) -> bool:
            return reaches(
                world, user, model=ProviderInstanceSettingModel, record_id=setting
            )

        assert sees(world.member) and sees(world.stranger) and sees(world.owner)
        denials = AccessDenialManager.as_root(model_registry)
        for user in (world.member, world.stranger):
            denials.create(
                resource_type="provider_instances",
                resource_id=instance,
                user_id=user.id,
                deny_view=True,
            )
        assert not sees(world.member) and not sees(world.stranger)
        assert sees(world.owner) and sees(world.editor)


def _body(context: ProbeContext) -> Dict[str, Any]:
    return {
        "resource_type": "rotations",
        "resource_id": context.extra["rotation"],
        "user_id": context.extra["named"],
        "deny_edit": True,
    }


def _probe_deny(context: ProbeContext) -> Any:
    return context.server.post(DENIALS, json=_body(context), headers=context.headers)


def _probe_list(context: ProbeContext) -> Any:
    return context.server.get(
        f"{DENIALS}/rotations/{context.extra['rotation']}", headers=context.headers
    )


def _probe_remove(context: ProbeContext) -> Any:
    denial = _probe_deny(context).json()
    version = if_match_of(denial)
    return context.server.delete(
        f"{DENIALS}/{denial['id']}", headers={**context.headers, **version}
    )


QUERY_PROBES = {
    "AccessDenialManager.deny_route": _probe_deny,
    "AccessDenialManager.denials_route": _probe_list,
    "AccessDenialManager.remove_route": _probe_remove,
}


def test_query_probes_flat_with_unrelated_data(world):
    routes = [
        route
        for route in iter_custom_routes(world.server.app)
        if route.manager.__name__ == "AccessDenialManager"
    ]
    assert {route.key for route in routes} == set(QUERY_PROBES)
    manager = world.server.app.state.model_registry.database_manager
    assert_probes_flat(
        routes,
        QUERY_PROBES,
        ProbeContext(
            server=world.server,
            user=world.owner,
            team=world.team,
            entity=None,
            headers=auth(world.owner),
            extra={"rotation": world.rotation.id, "named": world.member.id},
        ),
        manager.engine,
        # Not the denials: a copy names the same record, so it is no
        # unrelated data.
        [
            model.DB(manager.Base).__table__
            for model in (RotationModel, PermissionModel)
        ],
    )
