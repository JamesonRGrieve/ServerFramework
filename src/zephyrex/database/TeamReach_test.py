# SPDX-License-Identifier: AGPL-3.0-or-later
"""A requester's team reach is walked once per request, and never kept past
a write to teams or memberships, its time to live or its request.

rpg-ai, 2026-12-16: every permission filter carried the recursive team
walks, so one chat prompt ran them in 30 of its 41 statements (147 ms each
under an 8-lane load). Inside ``team_reach_scope`` the walks run once and
the filters name the teams found. That the ids admitted are the same is
proved table by table in Permission_filter_rewrite_test."""

import asyncio
import uuid
from contextlib import contextmanager
from typing import Any, Iterator, List

import pytest
from sqlalchemy import event

from zephyrex.database import StaticPermissions as SP
from zephyrex.lib.Environment import env
from zephyrex.logic.BLL_Auth import TeamModel
from zephyrex.logic.BLL_Providers import RotationManager, RotationModel
from zephyrex.testing.factories import add_user_to_team, create_team, create_user


@contextmanager
def _walks(engine: Any) -> Iterator[List[str]]:
    """The statements run on ``engine`` that walk a hierarchy."""
    seen: List[str] = []

    def record(conn, cursor, statement, parameters, context, executemany):
        if "RECURSIVE" in statement.upper():
            seen.append(statement)

    event.listen(engine, "before_cursor_execute", record)
    try:
        yield seen
    finally:
        event.remove(engine, "before_cursor_execute", record)


def _team(server: Any, owner: Any, parent_id: Any = None) -> Any:
    return create_team(
        server, owner.id, name=f"reach {uuid.uuid4().hex[:8]}", parent_id=parent_id
    )


def _rotation_in(model_registry: Any, owner: Any, team: Any) -> Any:
    return RotationManager(requester_id=owner.id, model_registry=model_registry).create(
        name=f"rotation_{uuid.uuid4().hex[:8]}", team_id=team.id
    )


def _sees(model_registry: Any, viewer: Any, record: Any, model: Any) -> bool:
    records = model.DB(model_registry.DB.manager.Base)
    return bool(
        records.list(
            requester_id=viewer.id, model_registry=model_registry, id=record.id
        )
    )


@pytest.fixture
def family(server: Any, model_registry: Any) -> Any:
    """A member of a sub-team, its parent's rotation, and a team they are
    not in with a rotation of its own."""
    owner, member = create_user(server), create_user(server)
    parent = _team(server, owner)
    child = _team(server, owner, parent_id=parent.id)
    other = _team(server, owner)
    add_user_to_team(server, member.id, child.id, env("USER_ROLE_ID"))
    return {
        "owner": owner,
        "member": member,
        "parent": parent,
        "child": child,
        "other": other,
        "parent_rotation": _rotation_in(model_registry, owner, parent),
        "other_rotation": _rotation_in(model_registry, owner, other),
    }


def _reads(model_registry: Any, family: Any) -> List[bool]:
    member = family["member"]
    return [
        _sees(model_registry, member, family["parent_rotation"], RotationModel),
        _sees(model_registry, member, family["other_rotation"], RotationModel),
        _sees(model_registry, member, family["parent"], TeamModel),
        _sees(model_registry, member, family["child"], TeamModel),
        _sees(model_registry, member, family["other"], TeamModel),
    ]


def test_a_scope_walks_the_hierarchy_once(model_registry, family):
    engine = model_registry.DB.manager.engine
    with _walks(engine) as outside:
        unscoped = _reads(model_registry, family)
    with SP.team_reach_scope():
        with _walks(engine) as inside:
            scoped = _reads(model_registry, family)

    assert unscoped == scoped == [True, False, True, True, False]
    assert len(outside) >= len(unscoped)
    assert len(inside) == 1, inside


def test_a_membership_written_in_the_request_counts_at_once(
    server, model_registry, family
):
    member = family["member"]
    with SP.team_reach_scope():
        assert not _sees(
            model_registry, member, family["other_rotation"], RotationModel
        )
        add_user_to_team(server, member.id, family["other"].id, env("USER_ROLE_ID"))
        assert _sees(model_registry, member, family["other_rotation"], RotationModel)


def test_a_team_deleted_in_the_request_counts_at_once(model_registry, family):
    member = family["member"]
    with SP.team_reach_scope():
        assert _sees(model_registry, member, family["parent_rotation"], RotationModel)
        TeamModel.DB(model_registry.DB.manager.Base).delete(
            requester_id=env("ROOT_ID"),
            model_registry=model_registry,
            id=family["parent"].id,
        )
        assert not _sees(
            model_registry, member, family["parent_rotation"], RotationModel
        )


def test_a_reach_is_walked_again_past_its_time_to_live(
    model_registry, family, monkeypatch
):
    monkeypatch.setattr(SP, "TEAM_REACH_TTL_SECONDS", 0.0)
    engine = model_registry.DB.manager.engine
    with SP.team_reach_scope():
        with _walks(engine) as inside:
            _reads(model_registry, family)
    assert len(inside) > 1


def test_a_task_outliving_its_request_walks_again(model_registry, family):
    """A task the request started (a streamed reply) shares its context;
    once the request ends it must not keep a reach no write corrects."""
    base = model_registry.DB.manager.Base
    member = family["member"].id
    with SP.team_reach_scope():
        memo = SP._reach_memo.get()
    token = SP._reach_memo.set(memo)
    session = model_registry.DB.session()
    try:
        assert SP._team_reach(member, session, base).ids is None
    finally:
        session.close()
        SP._reach_memo.reset(token)


def test_a_task_outliving_its_request_can_open_its_own_scope(model_registry, family):
    """rpg-ai's turn body runs as a task long after its request's 204: it
    wraps its run in a scope of its own, which must not be the request's
    closed one."""
    base = model_registry.DB.manager.Base
    member = family["member"].id
    with SP.team_reach_scope():
        memo = SP._reach_memo.get()
    token = SP._reach_memo.set(memo)
    session = model_registry.DB.session()
    try:
        with SP.team_reach_scope():
            assert SP._reach_memo.get() is not memo
            assert SP._team_reach(member, session, base).ids is not None
        assert SP._reach_memo.get() is memo
    finally:
        session.close()
        SP._reach_memo.reset(token)


def test_a_reach_resolved_in_a_scope_names_the_teams_found(model_registry, family):
    base = model_registry.DB.manager.Base
    session = model_registry.DB.session()
    try:
        with SP.team_reach_scope():
            reach = SP._team_reach(family["member"].id, session, base)
    finally:
        session.close()
    assert reach.ids is not None
    up, down = reach.ids
    assert set(up) == {family["child"].id, family["parent"].id}
    assert set(down) == {family["child"].id}


def test_a_reach_names_the_teams_the_requester_administers(model_registry, family):
    """Their own teams only: the parent's admin is no admin of the child's
    records, nor is a plain member of the child."""
    owned = {family[name].id for name in ("parent", "child", "other")}
    assert set(_resolve(model_registry, family["owner"]).administered) >= owned
    assert _resolve(model_registry, family["member"]).administered == ()


def test_a_team_made_in_the_request_is_administered_at_once(
    server, model_registry, family
):
    base = model_registry.DB.manager.Base
    with SP.team_reach_scope():
        for made in (False, True):
            if made:
                team = _team(server, family["member"])
            session = model_registry.DB.session()
            try:
                reach = SP._team_reach(family["member"].id, session, base)
            finally:
                session.close()
            assert reach.administered == ((team.id,) if made else ())


def test_without_a_session_or_a_scope_the_filter_keeps_the_walks(
    model_registry, family
):
    base = model_registry.DB.manager.Base
    member = family["member"].id
    session = model_registry.DB.session()
    try:
        assert SP._team_reach(member, session, base).ids is None
        with SP.team_reach_scope():
            assert SP._team_reach(member, None, base).ids is None
    finally:
        session.close()


@pytest.mark.parametrize(
    "statement",
    [
        "INSERT INTO user_teams (id, user_id) VALUES (?, ?)",
        "UPDATE teams SET deleted_at=? WHERE teams.id = ?",
        'DELETE FROM "user_teams" WHERE user_teams.id = %(id)s',
        "  update `teams` set name=?",
        'UPDATE "public"."user_teams" SET enabled=%(enabled)s',
    ],
)
def test_a_team_or_membership_write_is_noticed(statement):
    assert SP._REACH_WRITE.match(statement)


@pytest.mark.parametrize(
    "statement",
    [
        "SELECT teams.id FROM teams",
        "UPDATE teams_archive SET x=?",
        "INSERT INTO user_teams_log (id) VALUES (?)",
        "UPDATE users SET name=? WHERE users.id IN (SELECT user_id FROM user_teams)",
    ],
)
def test_other_statements_keep_the_reach(statement):
    assert not SP._REACH_WRITE.match(statement)


def test_the_middleware_opens_a_scope_per_request():
    seen: List[Any] = []

    async def app(scope, receive, send):
        seen.append(SP._reach_memo.get())

    middleware = SP.TeamReachMiddleware(app)
    asyncio.run(middleware({"type": "http"}, None, None))
    asyncio.run(middleware({"type": "lifespan"}, None, None))

    assert isinstance(seen[0], SP._ReachMemo)
    assert seen[1] is None
    assert SP._reach_memo.get() is None


def _resolve(model_registry: Any, user: Any) -> Any:
    session = model_registry.DB.session()
    try:
        with SP.team_reach_scope():
            return SP._team_reach(user.id, session, model_registry.DB.manager.Base)
    finally:
        session.close()


def test_the_walk_is_built_once_and_bound_to_each_requester(
    server, model_registry, family, monkeypatch
):
    """RPG, 2026-12-23: building the walk cost about as much as running it,
    on every request. It is built once per base; each request binds its
    own requester, so one requester's teams never answer for another's."""
    outsider = create_user(server)
    add_user_to_team(server, outsider.id, family["other"].id, env("USER_ROLE_ID"))
    _resolve(model_registry, family["member"])
    # Counted from here: the writes above check permissions with walks of
    # their own, outside any request's scope.
    built: List[str] = []
    build = SP._get_admin_accessible_team_ids_cte

    def counted(*args: Any, **kwargs: Any) -> Any:
        built.append("walk")
        return build(*args, **kwargs)

    monkeypatch.setattr(SP, "_get_admin_accessible_team_ids_cte", counted)
    member_reach = _resolve(model_registry, family["member"])
    outsider_reach = _resolve(model_registry, outsider)

    assert built == []
    assert set(member_reach.ids[0]) == {family["child"].id, family["parent"].id}
    assert set(member_reach.ids[1]) == {family["child"].id}
    assert outsider_reach.ids == ((family["other"].id,), (family["other"].id,))
