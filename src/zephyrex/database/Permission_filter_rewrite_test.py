# SPDX-License-Identifier: AGPL-3.0-or-later
"""The permission filter's rewrite admits exactly what it admitted before,
on a real database, and its grants stay uncorrelated.

The rewrite (sf-lat-04): each live-team check became a primary-key EXISTS
on teams, not ``IN (SELECT id FROM teams WHERE deleted_at IS NULL)``; the
three Permission grants and the users rule's shared-team grant became
uncorrelated ``id IN (SELECT ...)``, not an EXISTS correlated to each row.
After ANALYZE, SQLite drove the whole statement from the correlated grant
EXISTS: message.list went from 258 ms to 57 s of database time.

The builders as they stood before the rewrite are frozen below
(``_old_*``), patched in for the "before" side. Every table, viewer and
permission level must give the same ids both ways, on a fixture with users
in no team, one team and nested teams, grants by user, team and role,
deleted and expired grants and memberships, deleted teams, and SYSTEM rows
on a catalog (shared_when_system) and off one.
"""

import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, FrozenSet, Iterator, List, Optional, Tuple, Type

import pytest
import sqlalchemy as sa
from sqlalchemy import (
    Integer,
    and_,
    exists,
    func,
    literal,
    or_,
    select,
    union_all,
)
from sqlalchemy.orm import Session, aliased
from sqlalchemy.sql.elements import BinaryExpression
from sqlalchemy.sql.operators import in_op
from sqlalchemy.sql.selectable import CTE, Select

from zephyrex.database import StaticPermissions as SP
from zephyrex.database.StaticPermissions import (
    PermissionType,
    _acl_hooks,
    _active,
    _in_live_team_hierarchy,
    _invitation_hooks,
    _resolve_db_class,
    is_root_id,
    is_system_id,
)
from zephyrex.extensions.acl_rbac.BLL_ACL import PermissionModel
from zephyrex.lib.Environment import env
from zephyrex.logic.BLL_Auth import RoleModel, TeamModel, UserModel, UserTeamModel
from zephyrex.logic.BLL_Providers import (
    ProviderInstanceModel,
    ProviderInstanceSettingModel,
    ProviderModel,
)
from zephyrex.testing.factories import (
    add_user_to_team,
    create_role,
    create_team,
    create_user,
)

# -- the builders before the rewrite, frozen ------------------------------


def _old_get_admin_accessible_team_ids_cte(
    user_id: str,
    db: Optional[Session],
    declarative_base: Any,
    max_depth: int = 5,
    memberships_only: bool = False,
) -> CTE:
    team_db_cls = TeamModel.DB(declarative_base)
    user_team_db_cls = UserTeamModel.DB(declarative_base)
    live_team = aliased(team_db_cls)
    live_team_ids = select(live_team.id).where(live_team.deleted_at.is_(None))
    membership_select = (
        select(
            user_team_db_cls.team_id.label("id"),
            user_team_db_cls.role_id.label("role_id"),
            func.cast(1, Integer).label("depth"),  # type: ignore[arg-type]
        )
        .where(user_team_db_cls.user_id == user_id)
        .where(user_team_db_cls.enabled == True)  # noqa: E712
        .where(_active(user_team_db_cls))
        .where(user_team_db_cls.team_id.in_(live_team_ids))
    )
    base_selects: List[Any] = [membership_select]
    invitation_db_class_hook = _invitation_hooks["invitation_db_class"]
    invitee_db_class_hook = _invitation_hooks["invitee_db_class"]
    invitation_db_cls = (
        invitation_db_class_hook(declarative_base)
        if not memberships_only and invitation_db_class_hook is not None
        else None
    )
    invitee_db_cls = (
        invitee_db_class_hook(declarative_base)
        if invitation_db_cls is not None and invitee_db_class_hook is not None
        else None
    )
    if invitation_db_cls is not None and invitee_db_cls is not None:
        invitation_filters = [
            invitation_db_cls.team_id.isnot(None),
            invitation_db_cls.team_id.in_(live_team_ids),
        ]
        if hasattr(invitation_db_cls, "deleted_at"):
            invitation_filters.append(invitation_db_cls.deleted_at.is_(None))
        if hasattr(invitation_db_cls, "expires_at"):
            invitation_filters.append(_active(invitation_db_cls))
        direct = select(
            invitation_db_cls.team_id.label("id"),
            invitation_db_cls.role_id.label("role_id"),
            func.cast(1, Integer).label("depth"),  # type: ignore[arg-type]
        ).where(invitation_db_cls.user_id == user_id)
        for condition in invitation_filters:
            direct = direct.where(condition)
        base_selects.append(direct)
        invitee = (
            select(
                invitation_db_cls.team_id.label("id"),
                invitation_db_cls.role_id.label("role_id"),
                func.cast(1, Integer).label("depth"),  # type: ignore[arg-type]
            )
            .select_from(invitation_db_cls)
            .join(invitee_db_cls, invitee_db_cls.invitation_id == invitation_db_cls.id)
            .where(invitee_db_cls.user_id == user_id)
        )
        for condition in invitation_filters:
            invitee = invitee.where(condition)
        if hasattr(invitee_db_cls, "deleted_at"):
            invitee = invitee.where(invitee_db_cls.deleted_at.is_(None))
        invitee = invitee.where(invitee_db_cls.declined_at.is_(None))
        base_selects.append(invitee)
    if len(base_selects) == 1:
        combined_base = base_selects[0]
    else:
        base_union = union_all(*base_selects).subquery()
        combined_base = select(
            base_union.c.id, base_union.c.role_id, base_union.c.depth
        )
    recursive_cte = combined_base.cte(recursive=True)
    cte_alias = aliased(recursive_cte)
    team_alias = aliased(team_db_cls)
    recursive_term = (
        select(
            team_alias.parent_id.label("id"),
            cte_alias.c.role_id,
            cte_alias.c.depth + 1,
        )
        .select_from(team_alias)
        .join(cte_alias, team_alias.id == cte_alias.c.id)
        .where(team_alias.parent_id.isnot(None))
        .where(cte_alias.c.depth < max_depth)
    )
    parent_alias = aliased(team_db_cls)
    recursive_term = recursive_term.where(
        team_alias.parent_id.in_(
            select(parent_alias.id).where(parent_alias.deleted_at.is_(None))
        )
    )
    walked: CTE = recursive_cte.union(recursive_term)
    return walked


def _old_live_sub_team_ids_cte(user_id: str, declarative_base: Any) -> CTE:
    team_db_cls = TeamModel.DB(declarative_base)
    user_team_db_cls = UserTeamModel.DB(declarative_base)
    live_team = aliased(team_db_cls)
    memberships = (
        select(user_team_db_cls.team_id.label("id"))
        .where(user_team_db_cls.user_id == user_id)
        .where(user_team_db_cls.enabled == True)  # noqa: E712
        .where(_active(user_team_db_cls))
        .where(
            user_team_db_cls.team_id.in_(
                select(live_team.id).where(live_team.deleted_at.is_(None))
            )
        )
    )
    sub_teams = memberships.cte(recursive=True)
    reached = aliased(sub_teams)
    child = aliased(team_db_cls)
    return sub_teams.union(
        select(child.id.label("id"))
        .select_from(child)
        .join(reached, child.parent_id == reached.c.id)
        .where(child.deleted_at.is_(None))
    )


def _old_live_membership_in(
    team_id_column: Any,
    user_id: str,
    declarative_base: Any,
    role_ids: Optional[CTE] = None,
) -> Any:
    team_db_cls = TeamModel.DB(declarative_base)
    user_team_db_cls = UserTeamModel.DB(declarative_base)
    live_team = aliased(team_db_cls)
    conditions = [
        user_team_db_cls.user_id == user_id,
        user_team_db_cls.team_id == team_id_column,
        user_team_db_cls.enabled == True,  # noqa: E712
        _active(user_team_db_cls),
        team_id_column.in_(select(live_team.id).where(live_team.deleted_at.is_(None))),
    ]
    if role_ids is not None:
        conditions.append(user_team_db_cls.role_id.in_(select(role_ids.c.id)))
    return exists().where(and_(*conditions))


def _old_build_direct_permission_filter(
    user_id: str,
    resource_cls: Type[Any],
    accessible_team_ids_cte: Any,
    db: Session,
    required_permission_level: PermissionType,
    declarative_base: Any,
) -> Any:
    # Today's callers pass the requester's reach; the old builder took the
    # walk itself.
    if isinstance(accessible_team_ids_cte, SP._TeamReach):
        accessible_team_ids_cte = _old_get_admin_accessible_team_ids_cte(
            user_id, None, declarative_base
        )
    permission_db_class_hook = _acl_hooks["permission_db_class"]
    if permission_db_class_hook is None:
        return literal(False)
    permission_db_cls = permission_db_class_hook(declarative_base)
    user_team_db_cls = UserTeamModel.DB(declarative_base)
    resource_db_cls = _resolve_db_class(resource_cls, declarative_base)
    permission_field = getattr(permission_db_cls, required_permission_level.value)
    user_perm_exists = exists().where(
        and_(
            permission_db_cls.resource_type == resource_db_cls.__tablename__,
            permission_db_cls.resource_id == resource_db_cls.id,
            permission_db_cls.user_id == user_id,
            permission_field == True,  # noqa: E712
            _active(permission_db_cls),
        )
    )
    team_perm_exists = exists().where(
        and_(
            permission_db_cls.resource_type == resource_db_cls.__tablename__,
            permission_db_cls.resource_id == resource_db_cls.id,
            permission_db_cls.team_id.in_(select(accessible_team_ids_cte.c.id)),
            # Not as it was: a grant to a team's role reached the whole team.
            permission_db_cls.role_id.is_(None),
            permission_field == True,  # noqa: E712
            _active(permission_db_cls),
        )
    )
    team_role_perm_exists = exists().where(
        and_(
            permission_db_cls.resource_type == resource_db_cls.__tablename__,
            permission_db_cls.resource_id == resource_db_cls.id,
            permission_db_cls.user_id.is_(None),
            permission_db_cls.team_id == user_team_db_cls.team_id,
            permission_db_cls.role_id == user_team_db_cls.role_id,
            user_team_db_cls.user_id == user_id,
            *SP.live_membership_filters(user_team_db_cls, declarative_base),
            permission_field == True,  # noqa: E712
            _active(permission_db_cls),
        )
    )
    user_roles_on_accessible_teams = (
        select(user_team_db_cls.role_id)
        .distinct()
        .join(
            accessible_team_ids_cte,
            user_team_db_cls.team_id == accessible_team_ids_cte.c.id,
        )
        .where(user_team_db_cls.user_id == user_id)
        .where(user_team_db_cls.enabled == True)  # noqa: E712
        .where(_active(user_team_db_cls))
    )
    role_perm_exists_specific = exists().where(
        and_(
            permission_db_cls.resource_type == resource_db_cls.__tablename__,
            permission_db_cls.resource_id == resource_db_cls.id,
            permission_db_cls.role_id.in_(user_roles_on_accessible_teams),
            permission_db_cls.user_id == None,  # noqa: E711
            permission_db_cls.team_id == None,  # noqa: E711
            permission_field == True,  # noqa: E712
            _active(permission_db_cls),
        )
    )
    return or_(
        user_perm_exists,
        team_perm_exists,
        team_role_perm_exists,
        role_perm_exists_specific,
    )


def _old_shares_live_team(
    users_db_cls: Any, user_id: str, declarative_base: Any, reach: Any = None
) -> Any:
    """The users rule's shared-team grant as it stood inline in
    ``_build_permission_filter``."""
    user_team_db_cls = UserTeamModel.DB(declarative_base)
    return exists().where(
        and_(
            user_team_db_cls.user_id == users_db_cls.id,
            _in_live_team_hierarchy(
                user_team_db_cls.team_id, user_id, declarative_base
            ),
            user_team_db_cls.enabled == True,  # noqa: E712
            _active(user_team_db_cls),
        )
    )


def _old_live_team_members_filter(
    requester_id: str, team_id: str, users_db_cls: Any, declarative_base: Any
) -> Any:
    team_db_cls = TeamModel.DB(declarative_base)
    user_team_db_cls = UserTeamModel.DB(declarative_base)
    live_team = aliased(team_db_cls)
    membership = and_(
        user_team_db_cls.user_id == users_db_cls.id,
        user_team_db_cls.team_id == team_id,
        user_team_db_cls.enabled == True,  # noqa: E712
        _active(user_team_db_cls),
        user_team_db_cls.team_id.in_(
            select(live_team.id).where(live_team.deleted_at.is_(None))
        ),
    )
    if is_root_id(requester_id) or is_system_id(requester_id):
        return exists().where(membership)
    return and_(
        exists().where(membership),
        _in_live_team_hierarchy(literal(team_id), requester_id, declarative_base),
    )


OLD = {
    "_get_admin_accessible_team_ids_cte": _old_get_admin_accessible_team_ids_cte,
    "_live_sub_team_ids_cte": _old_live_sub_team_ids_cte,
    "_live_membership_in": _old_live_membership_in,
    "_build_direct_permission_filter": _old_build_direct_permission_filter,
    "_shares_live_team": _old_shares_live_team,
    "live_team_members_filter": _old_live_team_members_filter,
}


@contextmanager
def _old_builders(base: Any) -> Iterator[None]:
    """StaticPermissions with the frozen builders patched in, its filter
    cache cleared on entering and leaving."""
    saved = {name: getattr(SP, name) for name in OLD}
    try:
        for name, fn in OLD.items():
            setattr(SP, name, fn)
        SP.clear_permission_filter_cache(base)
        yield
    finally:
        for name, fn in saved.items():
            setattr(SP, name, fn)
        SP.clear_permission_filter_cache(base)


# -- the fixture -----------------------------------------------------------

PAST = datetime.now(timezone.utc) - timedelta(days=1)


def _insert(engine: sa.Engine, table: sa.Table, **values: Any) -> str:
    """Insert one row, filling each required column the caller left out."""
    row = {key: value for key, value in values.items() if key in table.c}
    row.setdefault("id", str(uuid.uuid4()))
    now = datetime.now(timezone.utc)
    for col in table.columns:
        if col.name in row or col.nullable or col.default is not None:
            continue
        if col.server_default is not None:
            continue
        try:
            kind = col.type.python_type
        except NotImplementedError:
            kind = str
        if kind is bool:
            row[col.name] = False
        elif kind in (int, float):
            row[col.name] = 0
        elif kind is datetime:
            row[col.name] = now
        elif kind in (dict, list):
            row[col.name] = {}
        else:
            row[col.name] = f"rw-{col.name}-{uuid.uuid4().hex[:8]}"
    with engine.begin() as conn:
        conn.execute(table.insert(), [row])
    return str(row["id"])


def _stamp(engine: sa.Engine, table: sa.Table, row_id: str, **values: Any) -> None:
    with engine.begin() as conn:
        conn.execute(table.update().where(table.c.id == row_id).values(**values))


@pytest.fixture
def world(server: Any, model_registry: Any) -> Dict[str, Any]:
    base = model_registry.DB.manager.Base
    engine = model_registry.DB.manager.engine
    t = {
        model.__name__: model.DB(base).__table__
        for model in (
            UserTeamModel,
            TeamModel,
            PermissionModel,
            ProviderModel,
            ProviderInstanceModel,
            ProviderInstanceSettingModel,
        )
    }
    owner, alone, one, nested, deep, admin, gone = (
        create_user(server) for _ in range(7)
    )

    def team(parent: Any = None) -> Any:
        return create_team(
            server, owner.id, name=f"rw {uuid.uuid4().hex[:8]}", parent_id=parent
        )

    root = team()
    mid = team(root.id)
    leaf = team(mid.id)
    other = team()
    dead = team()
    dead_child = team(dead.id)
    role_x = create_role(server, owner.id, mid.id, name=f"rw_{uuid.uuid4().hex[:8]}")
    # A deleted team's roles: its members must lose them (_live_membership_in).
    role_dead = create_role(
        server, owner.id, dead.id, name=f"rw_{uuid.uuid4().hex[:8]}"
    )

    user_role, admin_role = env("USER_ROLE_ID"), env("ADMIN_ROLE_ID")
    add_user_to_team(server, one.id, other.id, user_role)
    add_user_to_team(server, nested.id, mid.id, role_x.id)
    add_user_to_team(server, deep.id, leaf.id, user_role)
    add_user_to_team(server, admin.id, root.id, admin_role)
    add_user_to_team(server, gone.id, dead.id, user_role)
    add_user_to_team(server, gone.id, dead_child.id, user_role)
    for team_id in (mid.id, other.id):
        add_user_to_team(server, gone.id, team_id, user_role)
    with engine.begin() as conn:
        memberships = t["UserTeamModel"]
        rows = conn.execute(
            select(memberships.c.id, memberships.c.team_id).where(
                memberships.c.user_id == gone.id
            )
        ).all()
    for row_id, team_id in rows:
        if team_id == mid.id:  # a removed membership
            _stamp(engine, memberships, row_id, deleted_at=PAST)
        elif team_id == other.id:  # an expired one
            _stamp(engine, memberships, row_id, expires_at=PAST)
    TeamModel.DB(base).delete(
        requester_id=env("ROOT_ID"), model_registry=model_registry, id=dead.id
    )

    system = env("SYSTEM_ID")
    provider = _insert(
        engine,
        t["ProviderModel"],
        name=f"rw catalog {uuid.uuid4().hex[:8]}",
        created_by_user_id=system,
    )

    def instance(**fields: Any) -> str:
        # Written as the owner: a row ROOT writes is the server's, which
        # would hide every grant on it.
        fields.setdefault("created_by_user_id", owner.id)
        return _insert(
            engine,
            t["ProviderInstanceModel"],
            name=f"rw {uuid.uuid4().hex[:8]}",
            provider_id=provider,
            **fields,
        )

    inst = {
        "owned_by_one": instance(user_id=one.id, created_by_user_id=one.id),
        "team_other": instance(team_id=other.id),
        "team_mid": instance(team_id=mid.id),
        "team_root": instance(team_id=root.id),
        "team_leaf": instance(team_id=leaf.id),
        "team_dead": instance(team_id=dead.id),
        "team_dead_child": instance(team_id=dead_child.id),
        "by_system": instance(created_by_user_id=system),
        "by_template": instance(created_by_user_id=env("TEMPLATE_ID")),
    }
    for name in (
        "grant_user",
        "grant_user_deleted",
        "grant_user_expired",
        "grant_user_view_only",
        "grant_team_mid",
        "grant_team_root",
        "grant_team_dead",
        "grant_role_x",
        "grant_role_x_on_team",
        "grant_role_x_on_mid",
    ):
        inst[name] = instance()

    def grant(
        resource: str, deleted: bool = False, expired: bool = False, **who: Any
    ) -> None:
        levels: Dict[str, bool] = {level.value: True for level in PermissionType}
        if who.pop("view_only", False):
            levels = {
                level.value: level is PermissionType.VIEW for level in PermissionType
            }
        row = {"user_id": None, "team_id": None, "role_id": None, **who}
        _insert(
            engine,
            t["PermissionModel"],
            resource_type=t["ProviderInstanceModel"].name,
            resource_id=inst[resource],
            created_by_user_id=owner.id,
            deleted_at=PAST if deleted else None,
            expires_at=PAST if expired else None,
            **levels,
            **row,
        )

    grant("grant_user", user_id=alone.id)
    grant("grant_user_deleted", user_id=alone.id, deleted=True)
    grant("grant_user_expired", user_id=one.id, expired=True)
    grant("grant_user_view_only", user_id=one.id, view_only=True)
    grant("grant_team_mid", team_id=mid.id)
    grant("grant_team_root", team_id=root.id)
    grant("grant_team_dead", team_id=dead.id)
    grant("grant_role_x", role_id=role_x.id)
    # A role grant that names a team is for that role in that team alone.
    grant("grant_role_x_on_team", role_id=role_x.id, team_id=other.id)
    grant("grant_role_x_on_mid", role_id=role_x.id, team_id=mid.id)

    settings = {
        name: _insert(
            engine,
            t["ProviderInstanceSettingModel"],
            provider_instance_id=inst[name],
            key=f"rw_{name}",
            value="v",
            created_by_user_id=owner.id,
        )
        for name in ("owned_by_one", "team_mid", "grant_user", "grant_role_x")
    }
    users = {
        "owner": owner,
        "alone": alone,
        "one": one,
        "nested": nested,
        "deep": deep,
        "admin": admin,
        "gone": gone,
    }
    return {
        "base": base,
        "engine": engine,
        "users": {name: user.id for name, user in users.items()},
        "teams": {
            "root": root.id,
            "mid": mid.id,
            "leaf": leaf.id,
            "other": other.id,
            "dead": dead.id,
            "dead_child": dead_child.id,
        },
        "instances": inst,
        "settings": settings,
        "provider": provider,
        "roles": {"x": role_x.id, "dead": role_dead.id},
    }


MODELS = (
    UserModel,
    TeamModel,
    UserTeamModel,
    RoleModel,
    PermissionModel,
    ProviderModel,
    ProviderInstanceModel,
    ProviderInstanceSettingModel,
)


def _viewers(world: Dict[str, Any]) -> Dict[str, str]:
    return {**world["users"], "ROOT": env("ROOT_ID"), "SYSTEM": env("SYSTEM_ID")}


def _visible(
    model_registry: Any, world: Dict[str, Any]
) -> Dict[Tuple[str, str, str], FrozenSet[str]]:
    """Every (table, viewer, level)'s admitted ids."""
    base, engine = world["base"], world["engine"]
    out: Dict[Tuple[str, str, str], FrozenSet[str]] = {}
    session = model_registry.DB.session()
    try:
        for model in MODELS:
            db_cls = model.DB(base)
            for name, viewer in _viewers(world).items():
                for level in PermissionType:
                    where = SP.generate_permission_filter(
                        viewer, db_cls, session, base, level
                    )
                    with engine.connect() as conn:
                        found: List[Any] = list(
                            conn.execute(select(db_cls.id).where(where)).scalars()
                        )
                        out[(db_cls.__tablename__, name, level.name)] = frozenset(
                            map(str, found)
                        )
    finally:
        session.close()
    return out


def _members(world: Dict[str, Any]) -> Dict[Tuple[str, str], FrozenSet[str]]:
    """Every (viewer, team)'s listed members."""
    base, engine = world["base"], world["engine"]
    users_db_cls = UserModel.DB(base)
    out: Dict[Tuple[str, str], FrozenSet[str]] = {}
    for name, viewer in _viewers(world).items():
        for team, team_id in world["teams"].items():
            where = SP.live_team_members_filter(viewer, team_id, users_db_cls, base)
            with engine.connect() as conn:
                found: List[Any] = list(
                    conn.execute(select(users_db_cls.id).where(where)).scalars()
                )
                out[(name, team)] = frozenset(map(str, found))
    return out


def _differences(
    old: Dict[Any, FrozenSet[str]], new: Dict[Any, FrozenSet[str]]
) -> Dict[Any, Dict[str, List[str]]]:
    return {
        key: {
            "lost": sorted(old[key] - new[key]),
            "gained": sorted(new[key] - old[key]),
        }
        for key in old
        if old[key] != new[key]
    }


# -- the proofs ------------------------------------------------------------


def test_the_rewrite_admits_exactly_what_the_old_filter_did(world, model_registry):
    assert _acl_hooks["permission_db_class"] is not None, "acl_rbac not loaded"
    new = _visible(model_registry, world)
    with _old_builders(world["base"]):
        old = _visible(model_registry, world)
    assert _differences(old, new) == {}

    # The fixture reaches each path it claims to, so equality means something.
    inst, u = world["instances"], world["users"]

    def sees(viewer: str, name: str, level: str = "VIEW") -> bool:
        return inst[name] in new[("provider_instances", viewer, level)]

    assert sees("alone", "grant_user")
    assert not sees("alone", "grant_user_deleted")
    assert not sees("one", "grant_user_expired")
    assert sees("one", "grant_user_view_only")
    assert not sees("one", "grant_user_view_only", "EDIT")
    assert sees("nested", "grant_team_mid") and sees("nested", "grant_team_root")
    assert sees("deep", "grant_team_mid")
    assert sees("nested", "grant_role_x")
    assert not sees("nested", "grant_role_x_on_team")
    # A member of the team who does not hold the role gets nothing by it.
    assert not sees("one", "grant_role_x_on_team")
    assert sees("nested", "grant_role_x_on_mid")
    assert not sees("deep", "grant_role_x_on_mid")
    # The owner wrote every instance, so it sees them all as their creator.
    others = [v for v in u if v != "owner"]
    assert not any(sees(v, "grant_team_dead") for v in others)
    assert not any(sees(v, "team_dead") for v in others)
    assert sees("gone", "team_dead_child")
    assert not sees("gone", "team_mid") and not sees("gone", "team_other")
    assert sees("one", "owned_by_one") and sees("one", "team_other")
    assert not any(sees(v, "by_system") for v in u)  # SYSTEM's, off a catalog
    assert world["provider"] in new[("providers", "alone", "VIEW")]
    settings = new[("provider_instance_settings", "alone", "VIEW")]
    assert world["settings"]["grant_user"] in settings
    assert world["settings"]["owned_by_one"] not in settings
    users_nested = new[("users", "nested", "VIEW")]
    assert {u["deep"], u["admin"], u["nested"]} <= users_nested
    assert u["one"] not in users_nested
    assert new[("users", "alone", "VIEW")] == {u["alone"]}
    roles = world["roles"]
    assert roles["x"] in new[("roles", "nested", "VIEW")]
    assert roles["dead"] not in new[("roles", "gone", "VIEW")]


def test_a_reach_resolved_per_request_admits_exactly_what_the_walks_do(
    world, model_registry
):
    """Inside a request scope each requester's team reach is read once and
    every filter names those teams literally (rpg-ai, 2026-12-16: the walks
    were 30 of one prompt's 41 statements). Every table, viewer and level
    must give the same ids as the walks."""
    walks = _visible(model_registry, world)
    with SP.team_reach_scope():
        resolved = _visible(model_registry, world)
        # The scoped side really named the teams (it was not the walks again).
        session = model_registry.DB.session()
        try:
            nested = world["users"]["nested"]
            assert SP._team_reach(nested, session, world["base"]).ids is not None
        finally:
            session.close()
    SP.clear_permission_filter_cache(world["base"])
    assert _differences(walks, resolved) == {}


def test_team_member_lists_are_unchanged(world, model_registry):
    new = _members(world)
    with _old_builders(world["base"]):
        old = _members(world)
    assert _differences(old, new) == {}
    u = world["users"]
    assert u["deep"] in new[("nested", "leaf")]
    assert new[("alone", "mid")] == frozenset()
    assert new[("owner", "dead")] == frozenset()


# -- the cliff guard ---------------------------------------------------------


def _correlated_to(clause: Any, table: sa.Table) -> bool:
    """Whether ``clause`` is anything but ``<column> IN (<select>)`` whose
    select, compiled alone, reads no ``table``: a select correlated to the
    outer row would pull that table into its own FROM."""
    if not (isinstance(clause, BinaryExpression) and clause.operator is in_op):
        return True
    inner = clause.right
    while not isinstance(inner, Select) and hasattr(inner, "element"):
        inner = inner.element  # through the Grouping / ScalarSelect around it
    if not isinstance(inner, Select):
        return True
    return table in inner.get_final_froms() or f"{table.name}." in str(inner)


def test_the_grants_are_uncorrelated_in_subqueries(world, model_registry):
    """After ANALYZE, SQLite drove a list from a grant EXISTS correlated to
    each row (message.list: 258 ms to 57 s, sf-lat-04). Each grant, and the
    users rule's shared-team grant, must stay an uncorrelated IN."""
    base, viewer = world["base"], world["users"]["nested"]
    instances = ProviderInstanceModel.DB(base)
    session = model_registry.DB.session()
    try:
        cte = SP._get_admin_accessible_team_ids_cte(viewer, session, base)
        # On the walks (outside a request) and on a reach resolved in one.
        reaches = (
            SP._TeamReach(viewer, base),
            SP._TeamReach(viewer, base, (("t-up",), ("t-down",))),
        )
        built = [
            SP._build_direct_permission_filter(
                viewer, instances, reach, session, PermissionType.VIEW, base
            )
            for reach in reaches
        ]
    finally:
        session.close()
    for grants in built:
        branches = list(grants.clauses)
        assert len(branches) == 4
        for branch in branches:
            assert not _correlated_to(branch, instances.__table__), str(branch)

    users = UserModel.DB(base)
    shared = SP._shares_live_team(users, viewer, base)
    assert not _correlated_to(shared, users.__table__), str(shared)

    # The guard itself: the old correlated form fails it.
    with _old_builders(base):
        session = model_registry.DB.session()
        try:
            old = SP._build_direct_permission_filter(
                viewer, instances, cte, session, PermissionType.VIEW, base
            )
        finally:
            session.close()
    assert all(_correlated_to(b, instances.__table__) for b in old.clauses)
