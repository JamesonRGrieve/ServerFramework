# SPDX-License-Identifier: AGPL-3.0-or-later
"""Purging what was deleted.

A delete in the framework is soft: the row is hidden (``deleted_at`` is set)
but stays in the database. With ``PRIVACY_PURGE_DELETED_AFTER_DAYS`` set, a
daily service removes for good every row, in every table of the app, deleted
longer ago than that: a deleted account, and everything erased with it, is
then gone rather than hidden.

A deleted row that anything still points at stays, so a foreign key's
``ON DELETE CASCADE`` can never take a live row with it (a live script filed
in a deleted folder, a payment record that names a deleted account). The
pointing rows go first: each pass purges what nothing names any more, and
passes repeat until one purges nothing.

A user under a legal hold (``BLL_Retention``) keeps everything: their account,
every row naming them as its user or creator, and every row whose foreign keys
lead to one of those, at any depth (a message in their deleted conversation).
Once the hold is released, the next pass purges them as any other.

Each pass is one transaction, and it takes the same lock as placing a hold
(``lock_holds``: an advisory lock on PostgreSQL, the single write lock on
SQLite) before it reads the holds. A hold is then either committed before
the pass reads the holds, and kept, or placed only once the pass has
committed: a ROOT whose hold was accepted never loses rows to a pass that
was running meanwhile. The holds are read again before each pass commits,
and one seen there (on a database without the lock) undoes the pass.

Only the tables the database has are purged or followed: the metadata also
holds the models of extensions the process imported but the app never
loaded, whose tables do not exist.

Purging removes rows only. An extension that keeps files beside its rows
deletes them when the row is deleted, as recordings and media do.
"""

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, FrozenSet, List, Optional, Set, Tuple, cast

from sqlalchemy import (
    MetaData,
    Table,
    and_,
    delete,
    exists,
    inspect,
    not_,
    or_,
    select,
    text,
    tuple_,
)
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from zephyrex.lib.Environment import env
from zephyrex.lib.Logging import logger
from zephyrex.logic.AbstractService import AbstractService

PURGE_SETTING = "PRIVACY_PURGE_DELETED_AFTER_DAYS"
SERVICE_ID = "privacy_purge_deleted"
DUE_SERVICE_ID = "privacy_due_erasures"
TICK_SECONDS = 24 * 60 * 60
# Each pass purges at least one more layer of rows that pointed at each other;
# no schema nests deeper than this.
MAX_PASSES = 50
# The columns that make a row a user's own.
OWNER_COLUMNS = ("user_id", "created_by_user_id")
# Values per IN list.
CHUNK = 500
# BLL_Retention.PrivacyLegalHoldModel's table, read through the purge's own session.
HOLDS_TABLE = "privacy_legal_holds"
# The advisory lock every hold placement and purge pass takes on PostgreSQL
# ("privacy!" as eight bytes).
HOLDS_LOCK_KEY = 0x7072697661637921

Kept = Dict[str, Set[Tuple[Any, ...]]]


def retention_from_setting() -> Optional[timedelta]:
    """How long a deleted row is kept, or None when the setting is unset
    (deletions then stay soft for ever)."""
    value = env(PURGE_SETTING).strip()
    if value == "":
        return None
    if not value.isdigit() or int(value) < 1:
        raise ValueError(
            f"{PURGE_SETTING} must be a whole number of days, at least 1 (got {value!r})"
        )
    return timedelta(days=int(value))


def present_tables(metadata: MetaData, session: Session) -> List[Table]:
    """``metadata``'s tables that this database has, in dependency order.
    The metadata holds every model the process imported, including those of
    extensions this app never loaded or migrated: those tables do not exist,
    and a query naming one fails the whole purge."""
    names = set(inspect(session.connection()).get_table_names())
    return [table for table in metadata.sorted_tables if table.name in names]


def _unreferenced(table: Table, tables: List[Table]) -> List[Any]:
    """A condition for each foreign key that points at ``table``: no row
    names this one (a row naming itself, as an account its own creator, does
    not count)."""
    conditions: List[Any] = []
    for referrer in tables:
        for key in referrer.foreign_keys:
            if key.column.table is not table:
                continue
            pointing = referrer.alias() if referrer is table else referrer
            match = pointing.c[key.parent.name] == table.c[key.column.name]
            if referrer is table:
                match = and_(
                    match,
                    *(
                        pointing.c[column.name] != column
                        for column in table.primary_key.columns
                    ),
                )
            conditions.append(not_(exists(select(1).where(match))))
    return conditions


def _key(table: Table) -> Any:
    """``table``'s primary key as one expression (a tuple for a composite one)."""
    columns = list(table.primary_key.columns)
    return columns[0] if len(columns) == 1 else tuple_(*columns)


def _chunks(values: List[Any]) -> List[List[Any]]:
    return [values[at : at + CHUNK] for at in range(0, len(values), CHUNK)]


def _in_list(rows: List[Tuple[Any, ...]]) -> List[Any]:
    """Primary keys for ``_key(table).in_``: the value for a one-column key."""
    return [row[0] if len(row) == 1 else row for row in rows]


def lock_holds(session: Session) -> None:
    """Serialize ``session``'s transaction, until it ends, with every other
    that places a legal hold or runs a purge pass: a hold is then either
    seen by a pass or placed only once the pass has committed.

    PostgreSQL: a transaction-scoped advisory lock on one fixed key.
    SQLite: its single write lock, taken up front by ``BEGIN IMMEDIATE``
    (pysqlite begins no transaction of its own before a write; inside one
    already open, as a test's rollback scope, the first write takes it).
    Other databases take no lock: the re-check before each pass commits
    still catches a hold placed earlier in the pass."""
    connection = session.connection()
    name = connection.dialect.name
    if name == "postgresql":
        session.execute(
            text("SELECT pg_advisory_xact_lock(:key)"), {"key": HOLDS_LOCK_KEY}
        )
    elif name == "sqlite":
        raw = connection.connection.dbapi_connection
        if raw is not None and not getattr(raw, "in_transaction", True):
            connection.exec_driver_sql("BEGIN IMMEDIATE")


def held_in(
    metadata: MetaData, session: Session, tables: Optional[List[Table]] = None
) -> FrozenSet[str]:
    """The users a hold is in place on, read through ``session`` (so inside
    its transaction); none when the app has no hold table."""
    names = {table.name for table in (tables or present_tables(metadata, session))}
    table = metadata.tables.get(HOLDS_TABLE)
    if table is None or table.name not in names:
        return frozenset()
    live = [table.c.released_at.is_(None)]
    if "deleted_at" in table.c:
        live.append(table.c.deleted_at.is_(None))
    found: List[Any] = list(
        session.execute(select(table.c.user_id).where(*live)).scalars()
    )
    return frozenset(str(item) for item in found)


def held_rows(
    metadata: MetaData,
    session: Session,
    held: FrozenSet[str],
    accounts: str,
    tables: Optional[List[Table]] = None,
) -> Kept:
    """The rows a legal hold keeps, by table name: each held account (in the
    ``accounts`` table), every row whose user or creator is held, and every
    row whose foreign keys lead to one of those, followed to the end."""
    kept: Kept = {}
    if not held:
        return kept
    keyed = [
        table
        for table in (tables or present_tables(metadata, session))
        if table.primary_key.columns
    ]
    present = {table.name for table in keyed}
    frontier: Kept = {}
    for table in keyed:
        owned = [table.c[name].in_(held) for name in OWNER_COLUMNS if name in table.c]
        if table.name == accounts and "id" in table.c:
            owned.append(table.c.id.in_(held))
        if owned:
            keys = list(table.primary_key.columns)
            rows = {
                tuple(row) for row in session.execute(select(*keys).where(or_(*owned)))
            }
            if rows:
                frontier[table.name] = rows
    while frontier:
        for name, rows in frontier.items():
            kept.setdefault(name, set()).update(rows)
        reached: Kept = {}
        for referrer in keyed:
            for key in referrer.foreign_keys:
                parent = key.column.table
                if parent.name not in frontier or parent.name not in present:
                    continue
                values = _referenced(session, parent, key.column, frontier[parent.name])
                keys = list(referrer.primary_key.columns)
                for chunk in _chunks(values):
                    found = {
                        tuple(row)
                        for row in session.execute(
                            select(*keys).where(referrer.c[key.parent.name].in_(chunk))
                        )
                    }
                    new = found - kept.get(referrer.name, set())
                    if new:
                        reached.setdefault(referrer.name, set()).update(new)
        frontier = reached
    return kept


def _referenced(
    session: Session, table: Table, column: Any, rows: Set[Tuple[Any, ...]]
) -> List[Any]:
    """``column``'s values in ``table``'s ``rows`` (given by primary key)."""
    keys = list(table.primary_key.columns)
    if keys == [column]:
        return [row[0] for row in rows]
    values: List[Any] = []
    for chunk in _chunks(list(rows)):
        match = _key(table).in_(_in_list(chunk))
        found: List[Any] = list(session.execute(select(column).where(match)).scalars())
        values.extend(item for item in found if item is not None)
    return values


def _deleted(session: Session, table: Table, where: Any) -> int:
    """Delete ``table``'s rows matching ``where`` in a savepoint, and say how
    many went (IntegrityError, with none gone, when a foreign key keeps one)."""
    with session.begin_nested():
        result = cast("CursorResult[Any]", session.execute(delete(table).where(where)))
        return int(result.rowcount or 0)


def _purge_table(
    table: Table,
    tables: List[Table],
    session: Session,
    cutoff: datetime,
    keep: Set[Tuple[Any, ...]],
) -> int:
    expired = and_(
        table.c.deleted_at.is_not(None),
        table.c.deleted_at < cutoff,
        *_unreferenced(table, tables),
        *(not_(_key(table).in_(_in_list(chunk))) for chunk in _chunks(list(keep))),
    )
    try:
        return _deleted(session, table, expired)
    except IntegrityError:
        pass
    # A foreign key the database holds but the models do not declare (a
    # migration's own), or a row that came to point at one since the check,
    # keeps a row: purge the others one by one around it.
    keys = list(table.primary_key.columns)
    purged = 0
    for row in session.execute(select(*keys).where(expired)).all():
        try:
            purged += _deleted(
                session, table, and_(*(key == value for key, value in zip(keys, row)))
            )
        except IntegrityError as exc:
            logger.info(
                "Purge of a %s row kept by a reference: %s", table.name, exc.orig
            )
    return purged


def _joined(first: Kept, second: Kept) -> Kept:
    joined: Kept = {name: set(rows) for name, rows in first.items()}
    for name, rows in second.items():
        joined.setdefault(name, set()).update(rows)
    return joined


def purge_deleted(
    metadata: MetaData,
    session: Session,
    cutoff: datetime,
    keep: Optional[Kept] = None,
    accounts: Optional[str] = None,
) -> Dict[str, int]:
    """Remove every row deleted before ``cutoff`` (naive UTC, as ``deleted_at``
    is stored) that nothing points at and nothing keeps, and return how many
    went from each table.

    ``keep`` is kept as given. With ``accounts`` (the users table's name),
    each pass takes the holds lock (``lock_holds``), reads the holds through
    ``session`` and keeps their rows (``held_rows``), then reads them again
    before committing: a hold seen there (placed earlier in the pass, where
    no lock serialized it) rolls the pass back, and it runs again."""
    given = keep or {}
    purged: Dict[str, int] = {}
    for _ in range(MAX_PASSES):
        # One transaction per pass, serialized with hold placement.
        lock_holds(session)
        present = present_tables(metadata, session)
        tables = [table for table in present if "deleted_at" in table.c]
        held = held_in(metadata, session, present) if accounts else frozenset()
        kept = (
            _joined(given, held_rows(metadata, session, held, accounts, present))
            if accounts and held
            else given
        )
        counts: Dict[str, int] = {}
        # Referrers before what they refer to, where the schema orders them.
        for table in reversed(tables):
            count = _purge_table(
                table, present, session, cutoff, kept.get(table.name, set())
            )
            if count:
                counts[table.name] = count
        if accounts:
            placed = held_in(metadata, session, present) - held
            if placed:
                session.rollback()
                logger.warning(
                    "privacy: a hold on %s was placed during a purge pass; "
                    "the pass was undone and runs again",
                    ", ".join(sorted(placed)),
                )
                continue
        session.commit()
        for name, count in counts.items():
            purged[name] = purged.get(name, 0) + count
        if not counts:
            break
    return purged


class PurgeService(AbstractService):
    """Purges, once a day as ROOT, what was deleted more than ``retention`` ago."""

    def __init__(
        self,
        requester_id: str,
        model_registry: Any,
        retention: timedelta,
        interval_seconds: int = TICK_SECONDS,
        **kwargs: Any,
    ):
        super().__init__(
            requester_id=requester_id,
            interval_seconds=interval_seconds,
            service_id=SERVICE_ID,
            **kwargs,
        )
        self.model_registry = model_registry
        self.retention = retention

    def purge(self, now: Optional[datetime] = None) -> Dict[str, int]:
        moment = now or datetime.now(timezone.utc)
        cutoff = moment.astimezone(timezone.utc).replace(tzinfo=None) - self.retention
        from zephyrex.logic.BLL_Auth.user import UserModel
        from zephyrex.logic.RootAccess import db_for

        accounts = str(db_for(UserModel, self.model_registry).__tablename__)
        metadata = self.model_registry.DB.manager.Base.metadata
        session = self.model_registry.DB.session()
        try:
            # Holds are read inside each pass's own transaction, not here.
            return purge_deleted(metadata, session, cutoff, accounts=accounts)
        finally:
            session.close()

    async def update(self) -> None:
        import asyncio

        try:
            purged = await asyncio.to_thread(self.purge)
        except Exception as exc:  # the database is away: try again tomorrow
            logger.warning("privacy: purge failed (%s: %s)", type(exc).__name__, exc)
            return
        if purged:
            logger.info("privacy: purged deleted rows %s", purged)


class ErasureDueService(AbstractService):
    """Runs, once a day as ROOT, the erasures retention kept back that have
    fallen due (``BLL_Retention.run_due_erasures``); a failed one is tried
    again the next day."""

    def __init__(
        self,
        requester_id: str,
        model_registry: Any,
        interval_seconds: int = TICK_SECONDS,
        **kwargs: Any,
    ):
        super().__init__(
            requester_id=requester_id,
            interval_seconds=interval_seconds,
            service_id=DUE_SERVICE_ID,
            **kwargs,
        )
        self.model_registry = model_registry

    def run(self, now: Optional[datetime] = None) -> Dict[str, List[str]]:
        from zephyrex.extensions.privacy.BLL_Retention import run_due_erasures
        from zephyrex.extensions.privacy.Erasure import registered_erasers

        return run_due_erasures(self.model_registry, registered_erasers(), now)

    async def update(self) -> None:
        import asyncio

        try:
            ran = await asyncio.to_thread(self.run)
        except Exception as exc:  # the database is away: try again tomorrow
            logger.warning(
                "privacy: due erasures failed (%s: %s)", type(exc).__name__, exc
            )
            return
        if ran:
            logger.info("privacy: ran due erasures %s", ran)


def purge_services(model_registry: Any, requester_id: str) -> List[AbstractService]:
    """The daily purge, when the app turned it on, and the daily run of the
    erasures retention kept back."""
    services: List[AbstractService] = [
        ErasureDueService(requester_id=requester_id, model_registry=model_registry)
    ]
    retention = retention_from_setting()
    if retention is not None:
        services.append(
            PurgeService(
                requester_id=requester_id,
                model_registry=model_registry,
                retention=retention,
            )
        )
    return services
