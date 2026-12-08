# SPDX-License-Identifier: AGPL-3.0-or-later
"""The world the permission matrix asks its questions in, and the three
paths a question takes.

One team ``T`` with a parent ``P`` and a sub-team ``S``, and eight actors:

* ``creator``: a plain member of ``T``, who wrote the record under test;
* ``admin``: an admin of ``T`` (the ``admin`` role);
* ``member``: a plain member of ``T``;
* ``sub_member``: a plain member of ``S`` (below ``T``);
* ``parent_member``: a plain member of ``P`` (above ``T``);
* ``outsider``: a user in no team of the three;
* ``invitee``: a user with a pending invitation to ``T`` (an Invitee row
  naming them), and no membership;
* ``root``: ROOT.

A record is written straight into its table (``RowFactory``), filling the
columns its model requires, so every governed table gets one without a
hand-written fixture; how it is placed (owner, team, parent record) is the
matrix's declaration, not the factory's guess.

The three paths:

* ``filter``: ``generate_permission_filter`` (what list and search apply);
* ``check``: ``check_permission`` (what a single-record decision applies);
* ``manager``: the model's own manager, ``get`` for VIEW and ``update`` for
  EDIT (and ``delete`` for DELETE, on a fresh record), as a request runs it.
"""

import datetime as dt
import decimal
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, FrozenSet, List, Optional, Tuple

import sqlalchemy as sa
from fastapi import HTTPException
from sqlalchemy import and_, exists

from zephyrex.database.StaticPermissions import (
    PermissionResult,
    PermissionType,
    check_permission,
    generate_permission_filter,
    inherits_access,
    referenced_class,
)
from zephyrex.lib.Environment import env

ACTORS: Tuple[str, ...] = (
    "creator",
    "admin",
    "member",
    "sub_member",
    "parent_member",
    "outsider",
    "invitee",
    "root",
)
LEVELS: Tuple[str, ...] = ("VIEW", "EDIT", "DELETE", "SHARE")
PATHS: Tuple[str, ...] = ("filter", "check", "manager")

# The columns the matrix places a record with; the factory fills the rest.
PLACEMENT_COLUMNS = frozenset({"id", "user_id", "team_id", "created_by_user_id"})

GRANTED = "granted"
REFUSED = "refused"


def governed(db_cls: Any) -> bool:
    """Whether StaticPermissions decides who reaches ``db_cls``'s rows: it
    has an id and a column or declaration the filter keys on."""
    columns = set(db_cls.__table__.columns.keys())
    return "id" in columns and bool(
        columns & {"user_id", "team_id", "created_by_user_id"}
        or inherits_access(db_cls)
        or getattr(db_cls, "system", False)
    )


def shape(db_cls: Any) -> str:
    """What the filter keys on for ``db_cls``, for a review to read."""
    columns = set(db_cls.__table__.columns.keys())
    parts = [c for c in ("user_id", "team_id", "created_by_user_id") if c in columns]
    if inherits_access(db_cls):
        parts.append(f"inherits {list(db_cls.permission_references)}")
    if getattr(db_cls, "system", False):
        parts.append("system")
    if getattr(db_cls, "shared_when_system", False):
        parts.append("shared_when_system")
    return ", ".join(parts)


def _length(column: Any) -> Optional[int]:
    return getattr(column.type, "length", None)


def _plain_value(column: Any) -> Any:
    """A value of ``column``'s type for a column nothing else fills."""
    kind = column.type
    if isinstance(kind, sa.Enum):
        if kind.enum_class is not None:
            return next(iter(kind.enum_class))
        return kind.enums[0]
    try:
        python = kind.python_type
    except NotImplementedError:
        python = str
    if python is bool:
        return False
    if python is int:
        return 0
    if python is float:
        return 0.0
    if python is decimal.Decimal:
        return decimal.Decimal(0)
    if python is dt.datetime:
        return dt.datetime.now(dt.timezone.utc)
    if python is dt.date:
        return dt.date.today()
    if python is dict:
        return {}
    if python is list:
        return []
    if python is bytes:
        return b""
    text = f"pm-{column.name}-{uuid.uuid4().hex}"
    limit = _length(column)
    return text[:limit] if limit else text


def _needs_value(column: Any, not_null: FrozenSet[str]) -> bool:
    """Whether the row must carry ``column``: the database (not the model,
    which can say less) holds it NOT NULL and nothing supplies it."""
    return not (
        (column.nullable and column.name not in not_null)
        or column.default is not None
        or column.server_default is not None
        or column.primary_key
    )


@dataclass
class RowFactory:
    """Writes rows straight into their tables (below every manager), as
    ROOT would, filling what the model requires."""

    base: Any
    session_factory: Callable[[], Any]
    defaults: Dict[str, str] = field(default_factory=dict)
    _not_null: Dict[str, FrozenSet[str]] = field(default_factory=dict)

    def not_null(self, table: str) -> FrozenSet[str]:
        """The columns the database itself holds NOT NULL."""
        if table not in self._not_null:
            session = self.session_factory()
            try:
                columns = sa.inspect(session.get_bind()).get_columns(table)
            finally:
                session.close()
            self._not_null[table] = frozenset(
                c["name"] for c in columns if not c["nullable"]
            )
        return self._not_null[table]

    def classes(self) -> Dict[str, Any]:
        return {
            mapper.class_.__tablename__: mapper.class_
            for mapper in self.base.registry.mappers
            if hasattr(mapper.class_, "__tablename__")
        }

    def write(
        self,
        table: str,
        values: Dict[str, Any],
        creator: str,
        team: Optional[str],
        _seen: FrozenSet[str] = frozenset(),
    ) -> str:
        """Write one row of ``table`` with ``values``; every other required
        column is filled, a required foreign key with a parent row written
        the same way (by ``creator``, in ``team``)."""
        db_cls = self.classes()[table]
        row: Dict[str, Any] = {}
        columns = db_cls.__table__.columns
        if "id" in columns:
            row["id"] = str(uuid.uuid4())
        # A permission reference's parent, written as the record's, whether
        # or not its column declares a foreign key (provider_instance_id on
        # usages and extension abilities does not).
        references = (
            {f"{name}_id": name for name in db_cls.permission_references}
            if inherits_access(db_cls)
            else {}
        )
        for column_name, ref_name in references.items():
            if column_name in values:
                continue
            parent = referenced_class(db_cls, ref_name).__tablename__
            row[column_name] = self.write(
                parent,
                self.parent_placement(parent, creator, team),
                creator,
                team,
                _seen | {table},
            )
        not_null = self.not_null(table)
        for column in columns:
            name = column.name
            if name in values or name in row:
                continue
            if not (_needs_value(column, not_null) or name in references):
                continue
            row[name] = self._value(column, creator, team, _seen | {table})
        row.update(values)
        session = self.session_factory()
        try:
            session.execute(sa.insert(db_cls.__table__).values(**row))
            session.commit()
        finally:
            session.close()
        return str(row["id"])

    def _value(
        self, column: Any, creator: str, team: Optional[str], seen: FrozenSet[str]
    ) -> Any:
        targets = [fk.column.table.name for fk in column.foreign_keys]
        if not targets:
            return _plain_value(column)
        target = targets[0]
        if target == "users":
            return creator
        if target == "teams" and team is not None:
            return team
        if target in self.defaults:
            return self.defaults[target]
        if target in seen:
            if column.nullable:
                return None
            raise RuntimeError(f"a required cycle through {target}")
        # A fresh parent each time: a table keyed on its parents (one
        # provider per extension) takes no second row under the same ones.
        return self.write(
            target, self.parent_placement(target, creator, team), creator, team, seen
        )

    def parent_placement(
        self, table: str, creator: str, team: Optional[str]
    ) -> Dict[str, Any]:
        """A parent record is placed as the record under it: its creator's,
        in its team."""
        columns = self.classes()[table].__table__.columns
        values: Dict[str, Any] = {}
        if "created_by_user_id" in columns:
            values["created_by_user_id"] = creator
        if "user_id" in columns:
            values["user_id"] = creator
        if "team_id" in columns and team is not None:
            values["team_id"] = team
        return values


@dataclass
class World:
    """The teams, actors and factory one matrix module shares."""

    factory: RowFactory
    model_registry: Any
    ids: Dict[str, str]
    parent_team: str
    team: str
    sub_team: str
    invitation: Optional[str]
    invitee_row: Optional[str]

    @property
    def base(self) -> Any:
        return self.model_registry.DB.manager.Base

    def session(self) -> Any:
        return self.model_registry.DB.manager.get_session()


def build_world(server: Any, model_registry: Any) -> World:
    from zephyrex.testing.factories import create_user

    manager = model_registry.DB.manager
    root = env("ROOT_ID")
    factory = RowFactory(
        base=manager.Base,
        session_factory=manager.get_session,
        defaults={"roles": env("USER_ROLE_ID")},
    )
    ids = {actor: create_user(server).id for actor in ACTORS if actor != "root"}
    ids["root"] = root
    founder = create_user(server).id

    def team(parent: Optional[str], label: str) -> str:
        return factory.write(
            "teams",
            {
                "name": f"pm {label} {uuid.uuid4().hex[:6]}",
                "parent_id": parent,
                "created_by_user_id": founder if label != "T" else ids["creator"],
            },
            founder,
            None,
        )

    parent_team = team(None, "P")
    middle = team(parent_team, "T")
    sub_team = team(middle, "S")

    def join(user: str, team_id: str, role: str) -> None:
        factory.write(
            "user_teams",
            {
                "user_id": user,
                "team_id": team_id,
                "role_id": env(role),
                "enabled": True,
                "created_by_user_id": root,
            },
            root,
            team_id,
        )

    join(ids["creator"], middle, "USER_ROLE_ID")
    join(ids["admin"], middle, "ADMIN_ROLE_ID")
    join(ids["member"], middle, "USER_ROLE_ID")
    join(ids["sub_member"], sub_team, "USER_ROLE_ID")
    join(ids["parent_member"], parent_team, "USER_ROLE_ID")

    tables = factory.classes()
    invitation = invitee_row = None
    invitees = next((t for t in tables if t.lower() == "invitees"), None)
    if "invitations" in tables and invitees is not None:
        invitation = factory.write(
            "invitations",
            {
                "team_id": middle,
                "role_id": env("USER_ROLE_ID"),
                "created_by_user_id": ids["creator"],
                "user_id": None,
            },
            ids["creator"],
            middle,
        )
        invitee_row = factory.write(
            invitees,
            {
                "invitation_id": invitation,
                "user_id": ids["invitee"],
                "email": f"pm-{uuid.uuid4().hex[:8]}@example.com",
                "created_by_user_id": ids["creator"],
            },
            ids["creator"],
            middle,
        )
    return World(
        factory=factory,
        model_registry=model_registry,
        ids=ids,
        parent_team=parent_team,
        team=middle,
        sub_team=sub_team,
        invitation=invitation,
        invitee_row=invitee_row,
    )


def record_for(world: World, table: str) -> str:
    """The record each table is asked about: written by ``creator`` in
    ``T`` (owner, creator and team columns as it has them), except the
    tables whose rows are the world itself."""
    ids = world.ids
    if table == "users":
        return ids["creator"]
    if table == "teams":
        return world.team
    if table == "user_teams":
        session = world.session()
        try:
            db_cls = world.factory.classes()["user_teams"]
            return str(
                session.query(db_cls.id)
                .filter(db_cls.user_id == ids["creator"], db_cls.team_id == world.team)
                .scalar()
            )
        finally:
            session.close()
    if table == "invitations" and world.invitation:
        return world.invitation
    if table.lower() == "invitees" and world.invitee_row:
        return world.invitee_row
    if table == "roles":
        return world.factory.write(
            "roles",
            {
                "name": f"pm-role-{uuid.uuid4().hex[:6]}",
                "team_id": world.team,
                "parent_id": env("USER_ROLE_ID"),
                "created_by_user_id": ids["creator"],
            },
            ids["creator"],
            world.team,
        )
    return fresh_record(world, table)


def fresh_record(world: World, table: str) -> str:
    return world.factory.write(
        table,
        world.factory.parent_placement(table, world.ids["creator"], world.team),
        world.ids["creator"],
        world.team,
    )


def ask_filter(world: World, table: str, record: str, actor: str, level: str) -> str:
    db_cls = world.factory.classes()[table]
    session = world.session()
    try:
        condition = generate_permission_filter(
            world.ids[actor], db_cls, session, world.base, PermissionType[level]
        )
        found = session.query(
            exists().where(and_(db_cls.id == record, condition))
        ).scalar()
    finally:
        session.close()
    return GRANTED if found else REFUSED


def ask_check(world: World, table: str, record: str, actor: str, level: str) -> str:
    db_cls = world.factory.classes()[table]
    session = world.session()
    try:
        result, detail = check_permission(
            world.ids[actor], db_cls, record, session, world.base, PermissionType[level]
        )
    finally:
        session.close()
    if result is PermissionResult.ERROR:
        raise AssertionError(f"check_permission errored: {detail}")
    return GRANTED if result is PermissionResult.GRANTED else REFUSED


def managers_by_table(world: World) -> Dict[str, Any]:
    """Each table's manager: the ``AbstractBLLManager`` subclass whose
    ``Model`` maps to it (the router scan misses package BLLs such as
    BLL_Auth). Where several do, the one that declares a router wins, then
    the first by name."""
    from zephyrex.logic.AbstractLogicManager import AbstractBLLManager

    def subclasses(cls: Any) -> List[Any]:
        found = []
        for sub in cls.__subclasses__():
            found.append(sub)
            found.extend(subclasses(sub))
        return found

    candidates: Dict[str, List[Any]] = {}
    for manager in subclasses(AbstractBLLManager):
        model = manager.__dict__.get("Model") or getattr(manager, "_model", None)
        if model is None:
            try:
                model = manager.Model
            except Exception:  # a model-less manager answers nothing
                continue
        if model is None or not hasattr(model, "DB"):
            continue
        try:
            table = model.DB(world.base).__tablename__
        except Exception:  # a model of another app's extension
            continue
        candidates.setdefault(table, []).append(manager)
    return {
        table: sorted(
            found,
            key=lambda m: (not hasattr(m, "Router"), m.__module__, m.__qualname__),
        )[0]
        for table, found in candidates.items()
    }


# Fields the manager column never edits: placement, identity and authority.
_NOT_EDITED = PLACEMENT_COLUMNS | {
    "role_id",
    "parent_id",
    "enabled",
    "expires_at",
    "email",
    "code",
    "public_code",
}


def editable_field(manager: Any, db_cls: Any) -> Optional[str]:
    """A plain text field the manager's Update schema takes and the table
    stores, so an EDIT changes nothing that grants access."""
    update = getattr(manager.Model, "Update", None)
    if update is None:
        return None
    columns = db_cls.__table__.columns
    candidates: List[str] = []
    for name, info in update.model_fields.items():
        if name in _NOT_EDITED or name.endswith("_id") or name not in columns:
            continue
        if columns[name].foreign_keys:
            continue
        try:
            python = columns[name].type.python_type
        except NotImplementedError:
            continue
        if python is str:
            candidates.append(name)
    for preferred in ("description", "notes", "name", "friendly_name", "title"):
        if preferred in candidates:
            return preferred
    return candidates[0] if candidates else None


def ask_manager(
    world: World, manager: Any, table: str, record: str, actor: str, level: str
) -> str:
    """The manager's answer, as a request gets it: a 403 or 404 refuses."""
    instance = manager(
        requester_id=world.ids[actor], model_registry=world.model_registry
    )
    try:
        if level == "VIEW":
            instance.get(id=record)
        elif level == "EDIT":
            db_cls = world.factory.classes()[table]
            name = editable_field(manager, db_cls)
            if name is None:
                raise LookupError("no plain field to edit")
            value = f"pm-edit-{uuid.uuid4().hex[:8]}"
            limit = _length(db_cls.__table__.columns[name])
            instance.update(record, **{name: value[:limit] if limit else value})
        elif level == "DELETE":
            instance.delete(id=record)
        else:
            raise LookupError(f"the manager column does not ask {level}")
    except HTTPException as refused:
        if refused.status_code in (403, 404):
            return REFUSED
        raise AssertionError(
            f"manager {level} answered {refused.status_code}: {refused.detail}"
        )
    return GRANTED
