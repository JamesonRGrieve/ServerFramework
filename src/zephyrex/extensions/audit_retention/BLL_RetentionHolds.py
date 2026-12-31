# SPDX-License-Identifier: AGPL-3.0-or-later
"""Legal holds on whole classes of audit rows, kept in the database.

While a hold is in place on a registration's class, no retention pass deletes
that class's rows, whatever its window. Every worker reads the same rows: a
hold put back through one worker holds in the worker that runs the pass.

``audit_retention_holds`` is written by this module only. It has no manager,
so no REST or GraphQL route reads or writes it, and rows are never deleted. A
release fills a row's release columns once; putting a hold back adds a row.

A hold declared in code (``RetentionPolicy.legal_hold``) becomes a row the
first time it is seen, so a deploy that drops the declaration releases
nothing. Its reason is what tells one declaration from the next: released, it
stays released while the code still says the same, and a new reason is a new
hold.

Users under ``privacy``'s holds are asked through ``logic.LegalHolds``.
"""

from __future__ import annotations

import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import (
    Any,
    Callable,
    ClassVar,
    Dict,
    FrozenSet,
    Iterator,
    Optional,
    Protocol,
    Set,
    Tuple,
)

from fastapi import HTTPException
from pydantic import Field
from sqlalchemy import case, func, select, update

from zephyrex.logic.AbstractLogicManager import (
    ApplicationModel,
    ModelMeta,
    UpdateMixinModel,
)
from zephyrex.logic.LegalHolds import held_users, lock_holds
from zephyrex.logic.RootAccess import db_for, root_id
from zephyrex.pydantic2.registry import BaseModel, ModelRegistry
from zephyrex.pydantic2.sqlalchemy.indexes import TableIndex


class AuditRetentionHoldModel(ApplicationModel, UpdateMixinModel, metaclass=ModelMeta):
    """A legal hold on one class of audit rows: who placed it and why, and
    who released it and why. Never deleted: it is the hold's own record."""

    class_name: str = Field(..., description="The registration whose rows are held")
    reason: str = Field(..., description="Why it was placed")
    code_reason: Optional[str] = Field(
        None, description="The hold declared in code it records; none: placed by hand"
    )
    released_at: Optional[datetime] = Field(
        None, description="When it was released; none: in place"
    )
    released_by_user_id: Optional[str] = Field(None, description="Who released it")
    release_reason: Optional[str] = Field(None, description="Why it was released")
    table_comment: ClassVar[str] = (
        "Legal holds on audit classes: while one is in place, retention "
        "deletes none of the class's rows"
    )
    table_indexes: ClassVar[tuple[TableIndex, ...]] = (
        TableIndex(name="ix_audit_retention_holds_class_name", columns=("class_name",)),
    )

    class Create(BaseModel):
        class_name: str
        reason: str
        code_reason: Optional[str] = None

    class Update(BaseModel):
        released_at: Optional[datetime] = None
        released_by_user_id: Optional[str] = None
        release_reason: Optional[str] = None


@dataclass(frozen=True)
class Hold:
    """One hold on a class, in place or released."""

    class_name: str
    reason: str
    placed_by: Optional[str]
    placed_at: datetime
    code_reason: Optional[str] = None
    released_by: Optional[str] = None
    released_at: Optional[datetime] = None
    release_reason: Optional[str] = None

    @property
    def in_place(self) -> bool:
        return self.released_at is None


# What deleting asks last: the classes held, and the users held.
InPlace = Tuple[FrozenSet[str], FrozenSet[str]]


def held_already(class_name: str) -> HTTPException:
    return HTTPException(
        status_code=409, detail=f"{class_name} is already under a legal hold"
    )


def not_held(class_name: str) -> HTTPException:
    return HTTPException(
        status_code=404, detail=f"{class_name} is not under a legal hold"
    )


class Holds(Protocol):
    """Where the retention service keeps and reads holds. Each read raises
    when it cannot tell, and the service then deletes nothing."""

    def latest(self) -> Dict[str, Hold]:
        """Each class's hold in place, or else the last one placed."""

    def declared(self) -> Set[Tuple[str, str]]:
        """The class and reason of every hold ever recorded from code."""

    def place(self, class_name: str, reason: str, by: str) -> Hold:
        """Hold the class; 409 when it is held already."""

    def record_declared(self, class_name: str, reason: str) -> bool:
        """Record a hold declared in code, unless it ever was; whether it is
        new."""

    def release(self, class_name: str, reason: str, by: str) -> None:
        """Release every hold in place on the class; 404 when none is."""

    def deleting(self) -> Any:
        """A context in which rows are deleted: its value is :data:`InPlace`,
        read inside it."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


class DatabaseHolds:
    """The holds in the app's database. ``registry`` finds the app's model
    registry at each use: the service is often built before the app is."""

    def __init__(
        self, registry: Callable[[], Optional[Any]] = ModelRegistry.attached
    ) -> None:
        self._find_registry = registry

    @property
    def _registry(self) -> Any:
        registry = self._find_registry()
        if registry is None:
            raise RuntimeError("no app is bound to read the legal holds from")
        return registry

    @contextmanager
    def _writing(self) -> Iterator[Tuple[Any, Any]]:
        """The table and a session under the lock that placing a hold and
        deleting both take; committed at the end."""
        registry = self._registry
        session = registry.DB.session()
        try:
            lock_holds(session)
            yield db_for(AuditRetentionHoldModel, registry), session
            session.commit()
        except BaseException:
            session.rollback()
            raise
        finally:
            session.close()

    @contextmanager
    def _reading(self) -> Iterator[Tuple[Any, Any]]:
        """The table and a session of its own."""
        registry = self._registry
        session = registry.DB.session()
        try:
            yield db_for(AuditRetentionHoldModel, registry), session
        finally:
            session.close()

    def latest(self) -> Dict[str, Hold]:
        with self._reading() as (db, session):
            place = func.row_number().over(
                partition_by=db.class_name,
                order_by=(
                    case((db.released_at.is_(None), 0), else_=1),
                    db.created_at.desc(),
                    db.id.desc(),
                ),
            )
            ranked = select(db.id, place.label("place")).subquery()
            rows = session.execute(
                select(db).join(ranked, ranked.c.id == db.id).where(ranked.c.place == 1)
            ).scalars()
            return {
                row.class_name: Hold(
                    class_name=row.class_name,
                    reason=row.reason,
                    placed_by=row.created_by_user_id,
                    placed_at=row.created_at,
                    code_reason=row.code_reason,
                    released_by=row.released_by_user_id,
                    released_at=row.released_at,
                    release_reason=row.release_reason,
                )
                for row in rows
            }

    def declared(self) -> Set[Tuple[str, str]]:
        with self._reading() as (db, session):
            found = select(db.class_name, db.code_reason).distinct()
            rows = session.execute(found.where(db.code_reason.is_not(None)))
            return {(name, reason) for name, reason in rows}

    def _classes_held(self) -> FrozenSet[str]:
        with self._reading() as (db, session):
            held = select(db.class_name).where(db.released_at.is_(None)).distinct()
            return frozenset(session.execute(held).scalars())

    def place(self, class_name: str, reason: str, by: str) -> Hold:
        with self._writing() as (db, session):
            if session.execute(
                select(db.id)
                .where(db.class_name == class_name, db.released_at.is_(None))
                .limit(1)
            ).first():
                raise held_already(class_name)
            placed_at = _now()
            session.add(
                db(
                    id=str(uuid.uuid4()),
                    class_name=class_name,
                    reason=reason,
                    created_by_user_id=by,
                    created_at=placed_at,
                )
            )
        return Hold(class_name, reason, placed_by=by, placed_at=placed_at)

    def record_declared(self, class_name: str, reason: str) -> bool:
        with self._writing() as (db, session):
            if session.execute(
                select(db.id)
                .where(db.class_name == class_name, db.code_reason == reason)
                .limit(1)
            ).first():
                return False
            session.add(
                db(
                    id=str(uuid.uuid4()),
                    class_name=class_name,
                    reason=reason,
                    code_reason=reason,
                    created_by_user_id=root_id(),
                    created_at=_now(),
                )
            )
        return True

    def release(self, class_name: str, reason: str, by: str) -> None:
        with self._writing() as (db, session):
            released = session.execute(
                update(db)
                .where(db.class_name == class_name, db.released_at.is_(None))
                .values(
                    released_at=_now(), released_by_user_id=by, release_reason=reason
                )
                .execution_options(synchronize_session=False)
            )
            if not released.rowcount:
                raise not_held(class_name)

    @contextmanager
    def deleting(self) -> Iterator[InPlace]:
        """On PostgreSQL the holds lock is held throughout: a hold is read
        here, or is placed only once the rows are gone. Elsewhere nothing is
        locked, since SQLite's one write lock would stop the deletion itself:
        a hold placed between the read and the deletion comes too late for
        that batch."""
        registry = self._registry
        session = registry.DB.session()
        try:
            if session.get_bind().dialect.name == "postgresql":
                lock_holds(session)
            yield self._classes_held(), held_users(registry)
        finally:
            session.rollback()
            session.close()


__all__ = [
    "AuditRetentionHoldModel",
    "DatabaseHolds",
    "Hold",
    "Holds",
    "InPlace",
    "held_already",
    "not_held",
]
