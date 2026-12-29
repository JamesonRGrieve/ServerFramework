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
from typing import Any, Callable, Dict, FrozenSet, List, Optional, Sequence, Tuple

import sqlalchemy as sa
from fastapi import HTTPException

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


def _annotated_value(annotation: Any) -> Any:
    """A value the model's own field type takes, where its column's type says
    less (a Literal or Enum stored as text, a date stored as a datetime);
    ``_NO_VALUE`` if the annotation says nothing more."""
    import enum
    import typing

    origin = typing.get_origin(annotation)
    if origin is typing.Literal:
        return typing.get_args(annotation)[0]
    if origin is typing.Union:
        for option in typing.get_args(annotation):
            if option is not type(None):
                value = _annotated_value(option)
                if value is not _NO_VALUE:
                    return value
        return _NO_VALUE
    if isinstance(annotation, type):
        if issubclass(annotation, enum.Enum):
            return next(iter(annotation))
        if issubclass(annotation, dt.datetime):
            return dt.datetime.now(dt.timezone.utc)
        if issubclass(annotation, dt.date):
            return dt.date.today()
        if issubclass(annotation, bool):
            return False
        if issubclass(annotation, int):
            return 0
        if issubclass(annotation, float):
            return 0.0
        if issubclass(annotation, decimal.Decimal):
            return decimal.Decimal(0)
    return _NO_VALUE


_NO_VALUE = object()


def _stored(column: Any, value: Any) -> Any:
    """``value`` as ``column`` stores it: a number the model types as Decimal
    in a text column goes in as text (SQLite binds no Decimal)."""
    try:
        python = column.type.python_type
    except NotImplementedError:
        return value
    if python is str and isinstance(value, (decimal.Decimal, int, float)):
        if not isinstance(value, bool):
            return str(value)
    return value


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
    # This app's own mapped classes. The declarative base keeps every class
    # any app on the worker mapped, so after a few boots it also holds stale
    # ones (unstamped by this app's registry, so ownerless, and shadowing
    # this app's class of the same table name).
    models: Optional[FrozenSet[type]] = None
    # Each table's model field types, so a value is one the model reads back.
    annotations: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    # Values a table's validators insist on that no type says (a method type
    # checked against a list): (table, column) -> value.
    hints: Dict[Tuple[str, str], Any] = field(default_factory=dict)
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
            and (self.models is None or mapper.class_ in self.models)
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
            if column_name in values or column_name not in columns:
                # No column to fill: a reference naming a relation the table
                # does not have (finding 11, cost_summaries' meta_logging).
                continue
            parent_cls = referenced_class(db_cls, ref_name)
            if parent_cls is None:
                raise RuntimeError(f"{table}.{ref_name} references no table")
            parent = parent_cls.__tablename__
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
            if (column.table.name, column.name) in self.hints:
                return self.hints[(column.table.name, column.name)]
            annotation = self.annotations.get(column.table.name, {}).get(column.name)
            value = _annotated_value(annotation)
            if value is _NO_VALUE:
                return _plain_value(column)
            return _stored(column, value)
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
    # Why each manager refusal was a refusal: (table, level, actor) to the
    # status and detail it answered, for a cell that reads "granted []".
    refusals: Dict[Tuple[str, str, str], str] = field(default_factory=dict)

    @property
    def base(self) -> Any:
        return self.model_registry.DB.manager.Base

    def session(self) -> Any:
        return self.model_registry.DB.manager.get_session()


def _shipped(model: Any) -> bool:
    """Whether ``model`` (or a manager) is the framework's own, not one a
    test module defines (``AbstractLogicManager_test``'s, imported as ``src.zephyrex...``):
    the registry keeps a test's model once that test ran on the worker, and
    the matrix never declares it (sf-tests-45)."""
    parts = model.__module__.split(".")
    return parts[0] == "zephyrex" and not parts[-1].endswith("_test")


def _loaded(model: Any, extensions: Sequence[str]) -> bool:
    """Whether ``model`` is the core's or one of ``extensions``'."""
    parts = model.__module__.split(".")
    if parts[:2] != ["zephyrex", "extensions"] or len(parts) < 4:
        return True
    return parts[2] in extensions


def build_world(
    server: Any,
    model_registry: Any,
    hints: Optional[Dict[Tuple[str, str], Any]] = None,
    extensions: Optional[Sequence[str]] = None,
) -> World:
    """The world on ``server``. ``extensions``, when given, are the ones the
    server loaded: the model registry also holds models other tests in the
    process imported (sf-tests-38 and 39 saw different extension tables in
    the core server), so only the core's and these extensions' models count."""
    from zephyrex.testing.factories import create_user

    manager = model_registry.DB.manager
    db_models = {
        model: db_cls
        for model, db_cls in model_registry.db_models.items()
        if _shipped(model) and (extensions is None or _loaded(model, extensions))
    }
    root = env("ROOT_ID")
    factory = RowFactory(
        base=manager.Base,
        session_factory=manager.get_session,
        defaults={"roles": env("USER_ROLE_ID")},
        models=frozenset(db_models.values()),
        hints=dict(hints or {}),
        annotations={
            db_cls.__tablename__: {
                name: info.annotation for name, info in model.model_fields.items()
            }
            for model, db_cls in db_models.items()
            if hasattr(db_cls, "__tablename__")
        },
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
    # A member of T who has left (their membership deleted): finding 9's
    # author, asked about the records they wrote; not one of ACTORS.
    ids["departed"] = create_user(server).id
    factory.write(
        "user_teams",
        {
            "user_id": ids["departed"],
            "team_id": middle,
            "role_id": env("USER_ROLE_ID"),
            "enabled": True,
            "created_by_user_id": root,
            "deleted_at": dt.datetime.now(dt.timezone.utc),
        },
        root,
        middle,
    )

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
            sa.select(db_cls.id).where(db_cls.id == record, condition).exists()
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
    one that specializes no other (PinnedInstanceRotation is a
    RotationManager over an agent's instances), then the first by name. A
    manager a test module defines is never one: shard
    b's collection imports EmbeddingAttribution_test's ``Memories`` and
    ChainOffLoop_test's ``Runs``, whose requester is always a fake user, and
    they sorted ahead of the real managers (``src.`` before ``zephyrex.``),
    so ROOT's DELETE on memories and chain_runs was asked as "user-7" and
    "user-1" and refused (sf-tests-59)."""
    from zephyrex.logic.AbstractLogicManager import AbstractBLLManager

    def subclasses(cls: Any) -> List[Any]:
        found = []
        for sub in cls.__subclasses__():
            found.append(sub)
            found.extend(subclasses(sub))
        return found

    candidates: Dict[str, List[Any]] = {}
    for manager in subclasses(AbstractBLLManager):
        if not _shipped(manager):
            continue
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
            key=lambda m: (
                not hasattr(m, "Router"),
                any(other is not m and issubclass(m, other) for other in found),
                m.__module__,
                m.__qualname__,
            ),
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


def _without_none(annotation: Any) -> Any:
    """``X`` of an ``Optional[X]``; anything else as it is."""
    import typing

    if typing.get_origin(annotation) is not typing.Union:
        return annotation
    options = [a for a in typing.get_args(annotation) if a is not type(None)]
    return options[0] if len(options) == 1 else annotation


def editable_field(manager: Any, db_cls: Any) -> Optional[Tuple[str, Any]]:
    """A field the manager's Update schema takes and the table stores, and a
    new value for it, so an EDIT changes nothing that grants access: free
    text first, then a number, then a choice (a Literal's other value), then
    a flag."""
    import typing

    update = getattr(manager.Model, "Update", None)
    if update is None:
        return None
    columns = db_cls.__table__.columns
    texts: List[Tuple[str, Any]] = []
    others: List[Tuple[int, str, Any]] = []
    for name, info in update.model_fields.items():
        if name in _NOT_EDITED or name.endswith("_id") or name not in columns:
            continue
        if columns[name].foreign_keys:
            continue
        # The model's own type: an Update schema can say str where the model
        # takes a Literal (a run's status).
        stored = getattr(manager.Model, "model_fields", {}).get(name)
        annotation = stored.annotation if stored is not None else info.annotation
        annotation = _without_none(annotation)
        # ... or the other way round (a conversation agent's response style).
        narrower = _without_none(info.annotation)
        if typing.get_origin(narrower) is typing.Literal:
            annotation = narrower
        if typing.get_origin(annotation) is typing.Literal:
            choices = typing.get_args(annotation)
            others.append((2, name, choices[1] if len(choices) > 1 else choices[0]))
            continue
        if annotation is str:
            value = f"pm-edit-{uuid.uuid4().hex[:8]}"
            limit = _length(columns[name])
            texts.append((name, value[:limit] if limit else value))
        elif annotation is int:
            others.append((1, name, 1))
        elif annotation is bool:
            others.append((3, name, True))
    for preferred in ("description", "notes", "name", "friendly_name", "title"):
        for name, value in texts:
            if name == preferred:
                return name, value
    if texts:
        return texts[0]
    if others:
        _, name, value = sorted(others, key=lambda o: o[0])[0]
        return name, value
    return None


def ask_manager(
    world: World, manager: Any, table: str, record: str, actor: str, level: str
) -> str:
    """The manager's answer, as a request gets it: a 403 or 404 refuses,
    from the manager's construction too (a root-managed table refuses
    anyone else there)."""
    try:
        instance = manager(
            requester_id=world.ids[actor], model_registry=world.model_registry
        )
        if level == "VIEW":
            instance.get(id=record)
        elif level == "EDIT":
            db_cls = world.factory.classes()[table]
            edit = editable_field(manager, db_cls)
            if edit is None:
                raise LookupError("no field to edit")
            name, value = edit
            instance.update(record, **{name: value})
        elif level == "DELETE":
            instance.delete(id=record)
        else:
            raise LookupError(f"the manager column does not ask {level}")
    except HTTPException as refused:
        if refused.status_code in (403, 404):
            world.refusals[(table, level, actor)] = (
                f"{refused.status_code}: {refused.detail}"
            )
            return REFUSED
        raise AssertionError(
            f"manager {level} answered {refused.status_code}: {refused.detail}"
        )
    return GRANTED


def _payload_value(world: World, db_cls: Any, name: str, annotation: Any) -> Any:
    """A value for a required Create field nothing else sets: a fresh parent
    row for a reference, else one of the field's type."""
    import typing

    columns = db_cls.__table__.columns
    if name.endswith("_id") and name in columns:
        ref_name = name[: -len("_id")]
        parent = referenced_class(db_cls, ref_name)
        if parent is not None:
            table = parent.__tablename__
            if table not in world.factory.classes():
                raise LookupError(f"its {name} names {table}, not in this app")
            return world.factory.write(
                table,
                world.factory.parent_placement(table, world.ids["creator"], world.team),
                world.ids["creator"],
                world.team,
            )
    origin = typing.get_origin(annotation)
    if origin is typing.Literal:
        return typing.get_args(annotation)[0]
    if origin is typing.Union:
        options = [a for a in typing.get_args(annotation) if a is not type(None)]
        if options:
            return _payload_value(world, db_cls, name, options[0])
    if isinstance(annotation, type):
        import enum

        if issubclass(annotation, enum.Enum):
            return next(iter(annotation))
        if issubclass(annotation, bool):
            return False
        if issubclass(annotation, int):
            return 1
        if issubclass(annotation, float):
            return 1.0
        if issubclass(annotation, dt.datetime):
            return dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=1)
    if origin in (dict, typing.Dict) or annotation is dict:
        return {}
    if origin in (list, typing.List) or annotation is list:
        return []
    if name in columns:
        return _plain_value(columns[name])
    return f"pm-{name}-{uuid.uuid4().hex[:12]}"


def create_payload(
    world: World, manager: Any, actor: str, in_team: bool = True
) -> Dict[str, Any]:
    """A Create body for ``manager``'s model placing the record in T (or in
    no team, ``in_team=False``): the acting user as its owner where the model
    takes one, every other required field filled."""
    create = getattr(manager.Model, "Create", None)
    if create is None:
        raise LookupError("its model takes no Create body")
    db_cls = manager.Model.DB(world.base)
    payload: Dict[str, Any] = {}
    for name, info in create.model_fields.items():
        if name == "team_id":
            payload[name] = world.team
        elif name == "user_id":
            if in_team and "team_id" in create.model_fields and not info.is_required():
                # A team's record need not name a user too (some take one
                # or the other: data residency preferences).
                continue
            payload[name] = world.ids[actor]
        elif info.is_required():
            payload[name] = _payload_value(world, db_cls, name, info.annotation)
    if in_team and "team_id" not in payload:
        raise LookupError("its Create body takes no team_id")
    return payload


def ask_create(world: World, manager: Any, actor: str, in_team: bool = True) -> str:
    """Whether ``actor`` may create a record of ``manager``'s model in T
    (or anywhere, ``in_team=False``) through the manager, as a request
    would."""
    payload = create_payload(world, manager, actor, in_team)
    try:
        instance = manager(
            requester_id=world.ids[actor], model_registry=world.model_registry
        )
        instance.create(**payload)
    except HTTPException as refused:
        if refused.status_code in (403, 404):
            return REFUSED
        raise AssertionError(
            f"manager CREATE answered {refused.status_code}: {refused.detail}"
        )
    return GRANTED


def authored_record(world: World, table: str, author: str) -> str:
    """A record of ``table`` in T written by ``author`` (owner and creator)."""
    return world.factory.write(
        table,
        world.factory.parent_placement(table, world.ids[author], world.team),
        world.ids[author],
        world.team,
    )


def team_scoped(db_cls: Any) -> bool:
    return "team_id" in db_cls.__table__.columns


def ask(
    world: World,
    managers: Dict[str, Any],
    table: str,
    record: Callable[[], str],
    path: str,
    level: str,
    actor: str,
) -> str:
    """One actor's answer on one path; ``record`` gives the record asked
    about (a fresh one for a manager DELETE)."""
    if path == "filter":
        return ask_filter(world, table, record(), actor, level)
    if path == "check":
        return ask_check(world, table, record(), actor, level)
    manager = managers[table]
    target = fresh_record(world, table) if level == "DELETE" else record()
    return ask_manager(world, manager, table, target, actor, level)


def granted_set(
    world: World,
    managers: Dict[str, Any],
    table: str,
    record: Callable[[], str],
    path: str,
    level: str,
    actors: Tuple[str, ...] = ACTORS,
) -> FrozenSet[str]:
    """The actors granted ``level`` on ``table``'s record through ``path``."""
    return frozenset(
        actor
        for actor in actors
        if ask(world, managers, table, record, path, level, actor) == GRANTED
    )


# --- The declared rules, shared by the matrix modules --------------------
Rule = Dict[str, FrozenSet[str]]


def rule(
    view: Any,
    edit: Any,
    delete: Any = None,
    share: Any = None,
    create: Any = None,
) -> Rule:
    """Who is granted each level (ROOT always is). CREATE is creating a
    record in T, declared only for a table that takes a team."""
    edits = frozenset(edit)
    declared: Rule = {
        "VIEW": frozenset(view) | {"root"},
        "EDIT": edits | {"root"},
        "DELETE": (edits if delete is None else frozenset(delete)) | {"root"},
        "SHARE": (edits if share is None else frozenset(share)) | {"root"},
    }
    if create is not None:
        declared["CREATE"] = frozenset(create) | {"root"}
    return declared


# Who sees a team's records: its live members and the live members of its
# sub-teams. A pending invitation is not a membership.
TEAM_VIEWERS = frozenset({"creator", "admin", "member", "sub_member"})
# Who creates in a team: its live members, any role (Zephyrex Server,
# 2026-12-08); a record that moves money, credentials, access or policy, or
# speaks or spends for the team, its admins alone.
TEAM_CREATORS = frozenset({"creator", "admin", "member"})
TEAM_ADMINS = frozenset({"admin"})

# A record in a team: its viewers see it; its creator and the team's admins
# edit, delete and share it; its members create such records.
TEAM_RECORD = rule(view=TEAM_VIEWERS, edit={"creator", "admin"}, create=TEAM_CREATORS)
# The same, created by the team's admins alone.
ADMIN_CREATED_TEAM_RECORD = rule(
    view=TEAM_VIEWERS, edit={"creator", "admin"}, create=TEAM_ADMINS
)
# A record under a team record (permission_references): the parent's
# access; it takes no team of its own, so creating one is not asked here.
INHERITED_TEAM_RECORD = rule(view=TEAM_VIEWERS, edit={"creator", "admin"})
# System configuration (Zephyrex Server, 2026-12-08: RADIUS clients carry a
# shared secret, forward-auth rules decide who reaches an app): ROOT and
# SYSTEM write it and nobody else does anything with it. Its record is
# written by ROOT, and creating one is asked in no team.
SYSTEM_CONFIG = rule(view=(), edit=(), create=())

# A record in no team: its owner's alone.
OWN_RECORD = rule(view={"creator"}, edit={"creator"})
