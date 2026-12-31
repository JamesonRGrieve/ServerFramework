# SPDX-License-Identifier: AGPL-3.0-or-later
"""RetentionService — nightly archive + purge driver for Item 56.

Wraps :class:`logic.AbstractService.ScheduledService` so deployments can
schedule nightly retention passes against tagged audit-event classes.
The service walks every registered entry, identifies rows whose
retention window has expired, archives them where their policy says so
(``BLL_RetentionArchive``: encrypted, in the operator's cloud store), then
purges them via :func:`delete_callback`.
Legal holds suppress purge regardless of the window: a hold on the whole
class (``BLL_RetentionHolds``, which also records the ones declared in code as
``RetentionPolicy.legal_hold``), and ``privacy``'s holds on a user, which keep
the rows that name them. Holds that cannot be read suppress every purge.

Each retention pass emits an audit-of-the-audit event through the
optional :func:`audit_emit_callback`. That event itself carries the
``forever_default()`` retention policy so the regulator-defensible
chain is preserved.

The service does not own the rows. Callers wire the three
callbacks (:func:`expired_query_callback`, :func:`delete_callback`,
:func:`audit_emit_callback`); the framework
provides the schedule, the legal-hold check, the archive-success gate,
and the audit emission. This keeps the service composable with any
audit backend (InfluxDB, Postgres, S3, etc.) without baking a
particular store into the runtime.

Cross-references:
  - Item 56 — retention contract.
  - Item 28 — :class:`ScheduledService` is the runtime.
  - The ``cloud`` extension supplies the archive's store.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import (
    Any,
    Callable,
    Dict,
    FrozenSet,
    Iterable,
    Iterator,
    List,
    Optional,
    Sequence,
    Tuple,
)

from fastapi import HTTPException

from zephyrex.extensions.audit_retention.BLL_RetentionArchive import (
    MAX_LISTED,
    Archive,
    ArchiveDeleted,
    ArchiveRefused,
    Archives,
    CloudArchives,
    batches,
    live_accounts,
)
from zephyrex.extensions.audit_retention.BLL_RetentionHolds import (
    DatabaseHolds,
    Hold,
    Holds,
    InPlace,
    not_held,
)
from zephyrex.extensions.audit_retention.BLL_RetentionPolicy import (
    RetentionPolicy,
    forever_default,
)
from zephyrex.lib.Logging import logger

# The columns that name a user a row is about, in any audit row that has them.
# An audit log entry on a user's account (``resource_type`` "user") names them
# in ``resource_id`` as well.
USER_COLUMNS = ("user_id", "created_by_user_id")


def _operator_only(requester_id: str) -> None:
    from zephyrex.logic.AbstractLogicManager.ownership import server_side

    if not server_side(str(requester_id)):
        raise HTTPException(
            status_code=403, detail="Audit retention is the operator's only"
        )


def _root_itself_only(requester_id: str, does: str = "releases a legal hold") -> None:
    from zephyrex.logic.RequestAuth import acts_as_root_itself

    if not acts_as_root_itself(requester_id):
        raise HTTPException(
            status_code=403,
            detail=f"Only ROOT itself, with its configured key, {does}",
        )


def _told(failure: Exception) -> str:
    """What a report says of a failure: this extension's own words, else its
    kind alone, since a store's words can carry a bucket or a credential."""
    if isinstance(failure, ArchiveRefused):
        return str(failure)
    return type(failure).__name__


def _deleted() -> HTTPException:
    return HTTPException(status_code=409, detail="That archive was deleted")


def _cannot_tell(what: str, failure: Exception) -> HTTPException:
    logger.error("%s cannot be read: %s", what, type(failure).__name__)
    return HTTPException(
        status_code=503, detail=f"Nothing was done: {what} cannot be read"
    )


class LegalHoldReleaseUnaudited(RuntimeError):
    """A legal-hold release refused because its audit event could not be
    emitted: the hold stays in force, since a release that lifts the hold on
    held data must never happen without a record of who lifted it."""


@dataclass(frozen=True)
class RetentionRegistration:
    """One entry in the retention registry.

    Fields:
        name: a stable identifier for this registration; appears in the
            audit-of-the-audit event so operators can correlate passes
            across runs. Typically the audit-event class name.
        policy: the retention policy that governs this registration.
        expired_query: a callable returning expired rows as a list of
            dicts (or row-like mappings). Receives the cutoff ``datetime``
            past which rows are considered expired. The callable is
            responsible for honoring its own per-class filters.
        delete: a callable that purges the supplied rows from the live
            store and returns the count actually deleted.
        user_columns: this class's own columns that name a user, besides
            ``USER_COLUMNS``. A row naming a user under a ``privacy`` hold is
            kept. While any user is held, a row with none of these columns
            is kept too: nothing says it is not theirs.
        restore: a callable that puts archived rows back in the live store
            and returns how many it added. It must leave out a row whose id
            is there already, and write the others as they were, their own
            timestamps included, with no hook, notification or webhook. The
            rows come from JSON: a datetime is a string. None: this class's
            archives are not restored.
        names_users: False says that no row of this class is about a user, so
            one with no user column is nobody's rather than unknown.
    """

    name: str
    policy: RetentionPolicy
    expired_query: Callable[[datetime], Sequence[Dict[str, Any]]]
    delete: Callable[[Sequence[Dict[str, Any]]], int]
    user_columns: Tuple[str, ...] = ()
    restore: Optional[Callable[[Sequence[Dict[str, Any]]], int]] = None
    names_users: bool = True

    def users_in(self, row: Dict[str, Any]) -> Optional[FrozenSet[str]]:
        """The users ``row`` names; None when it cannot say."""
        named = [
            row[column]
            for column in (*USER_COLUMNS, *self.user_columns)
            if column in row
        ]
        if row.get("resource_type") == "user":
            named.append(row.get("resource_id"))
        if not named and self.names_users:
            return None
        return frozenset(str(user) for user in named if user)

    def may_name(self, row: Dict[str, Any], held: FrozenSet[str]) -> bool:
        """Whether ``row`` names a user in ``held``, or cannot say."""
        if not held:
            return False
        users = self.users_in(row)
        return users is None or bool(users & held)


@dataclass
class RetentionPassReport:
    """Summary of a single retention pass.

    Returned by :meth:`RetentionService.run_pass` and emitted as the
    audit-of-the-audit event payload. ``archives`` names each file
    stored, by its record's id and the SHA-256 of its stored bytes, so
    a regulator can verify it.
    """

    name: str
    archived_count: int = 0
    purged_count: int = 0
    skipped_due_to_legal_hold: int = 0
    skipped_due_to_user_hold: int = 0
    skipped_due_to_archive_failure: int = 0
    archives: List[Dict[str, Any]] = field(default_factory=list)
    started_at: Optional[datetime] = None
    finished_at: Optional[datetime] = None
    errors: List[str] = field(default_factory=list)


def _cutoff_for(policy: RetentionPolicy, now: datetime) -> Optional[datetime]:
    """Return the cutoff datetime, or None if the policy is indefinite."""
    seconds = policy.window_seconds()
    if seconds is None:
        return None
    return now - timedelta(seconds=seconds)


class RetentionService:
    """Item 56 driver. Use :func:`make_retention_scheduled_service` to
    wrap this in a :class:`ScheduledService` for runtime scheduling.

    The class itself is synchronous and side-effecting through the
    callback contract so it can be unit-tested without standing up
    the full asyncio scheduler.
    """

    def __init__(
        self,
        registrations: Iterable[RetentionRegistration],
        *,
        audit_emit: Optional[Callable[[Dict[str, Any]], None]] = None,
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        holds: Optional[Holds] = None,
        archives: Optional[Archives] = None,
        accounts: Callable[[FrozenSet[str]], FrozenSet[str]] = live_accounts,
    ) -> None:
        self._registrations: List[RetentionRegistration] = list(registrations)
        self._audit_emit = audit_emit
        self._clock = clock
        self._self_audit_policy = forever_default()
        self._holds: Holds = holds if holds is not None else DatabaseHolds()
        self._archives: Archives = archives if archives is not None else CloudArchives()
        self._accounts = accounts

    @property
    def registrations(self) -> List[RetentionRegistration]:
        return list(self._registrations)

    # -- Legal holds -----------------------------------------------------------

    def record_declared_holds(self) -> None:
        """Record each hold the code declares, the first time it is seen:
        from then on only a release lifts it, not a deploy that drops it."""
        if not any(reg.policy.legal_hold is not None for reg in self._registrations):
            return
        # Read first: recording takes the lock that deleting takes.
        seen = self._holds.declared()
        for reg in self._registrations:
            declared = reg.policy.legal_hold
            if declared is None or (reg.name, declared) in seen:
                continue
            if self._holds.record_declared(reg.name, declared):
                self._emit_placed(reg.name, declared, "code")

    def _latest(self) -> Dict[str, Hold]:
        self.record_declared_holds()
        return self._holds.latest()

    def policies(self, *, requester_id: str) -> List[Dict[str, Any]]:
        """Each registered class: how long its rows are kept, whether they
        are archived first, and whether it is held."""
        _operator_only(requester_id)
        latest = self._latest()
        return [
            {
                "class_name": reg.name,
                "window": reg.policy.window,
                "archives": reg.policy.archives(),
                "held": reg.name in latest and latest[reg.name].in_place,
            }
            for reg in self._registrations
        ]

    def legal_holds(self, *, requester_id: str) -> List[Dict[str, Any]]:
        """Each class that is or was held: its hold in place, or the last
        one released. A class no longer registered is listed too: its hold
        applies as soon as it is registered again."""
        _operator_only(requester_id)
        registered = {reg.name for reg in self._registrations}
        return [
            {
                "class_name": name,
                "registered": name in registered,
                "held": hold.in_place,
                "reason": hold.reason,
                "placed_by": hold.placed_by,
                "placed_at": hold.placed_at.isoformat(),
                "released_by": hold.released_by,
                "released_at": (
                    hold.released_at.isoformat() if hold.released_at else None
                ),
                "release_reason": hold.release_reason,
            }
            for name, hold in sorted(self._latest().items())
        ]

    def place_legal_hold(
        self, registration_name: str, *, reason: str, requester_id: str
    ) -> Hold:
        """Hold a registered class (404 for any other, 409 when it is held
        already): no pass deletes its rows until ROOT releases it. The hold
        stands even when its audit event fails, which is logged: keeping data
        is the safe side."""
        _operator_only(requester_id)
        if registration_name not in {reg.name for reg in self._registrations}:
            raise HTTPException(
                status_code=404, detail=f"{registration_name} is not registered"
            )
        self.record_declared_holds()
        hold = self._holds.place(registration_name, reason, str(requester_id))
        self._emit_placed(registration_name, reason, str(requester_id))
        return hold

    def release_legal_hold(
        self,
        registration_name: str,
        *,
        reason: str,
        requester_id: str,
    ) -> str:
        """Release every hold in place on ``registration_name`` (404 when
        there is none): the next pass deletes its expired rows. ROOT itself
        only (``RequestAuth.acts_as_root_itself``).

        Emits an audit event with class ``retention_legal_hold_release`` and
        returns its event id. The event is emitted first, and the hold is
        released only once it is recorded: if ``audit_emit`` raises, nothing
        is released, the failure is logged with the event, and
        :class:`LegalHoldReleaseUnaudited` is raised. If the release itself
        then fails, a ``retention_legal_hold_release_failed`` event with the
        same event id follows, and the failure is raised. With no ``audit_emit``
        configured, the hold's own row is the record of who released it, and
        a warning says so.
        """
        _root_itself_only(requester_id)
        hold = self._latest().get(registration_name)
        if hold is None or not hold.in_place:
            raise not_held(registration_name)
        event_id = uuid.uuid4().hex
        if self._audit_emit is not None:
            payload = self._event(
                "retention_legal_hold_release",
                event_id=event_id,
                registration_name=registration_name,
                reason=reason,
                requester_id=requester_id,
                released_at=self._clock().isoformat(),
            )
            try:
                self._audit_emit(payload)
            except Exception as exc:  # noqa: BLE001
                logger.error(
                    "legal-hold release refused, its audit event failed: %s",
                    json.dumps(payload, default=str),
                    exc_info=True,
                )
                raise LegalHoldReleaseUnaudited(
                    f"the release of {registration_name!r} could not be audited; "
                    "the legal hold stays in force"
                ) from exc
        else:
            logger.warning(
                "legal hold on %s released by %s with no audit_emit configured; "
                "only the hold's own row records it",
                registration_name,
                requester_id,
            )
        try:
            self._holds.release(registration_name, reason, str(requester_id))
        except Exception as exc:
            self._emit_failed(
                "retention_legal_hold_release_failed",
                event_id,
                exc,
                registration_name=registration_name,
                requester_id=requester_id,
            )
            raise
        return event_id

    def _emit_failed(
        self, event_class: str, event_id: str, failure: Exception, **fields: Any
    ) -> None:
        """Correct the event already sent: what it announced failed. The
        failure is named by its kind only."""
        kind = type(failure).__name__
        logger.error("%s (%s): %s", event_class, event_id, kind)
        if self._audit_emit is None:
            return
        try:
            self._audit_emit(
                self._event(
                    event_class,
                    event_id=event_id,
                    **fields,
                    failure=kind,
                    failed_at=self._clock().isoformat(),
                )
            )
        except Exception:  # noqa: BLE001
            logger.error(
                "Event %s stands uncorrected: what it announced failed",
                event_id,
                exc_info=True,
            )

    def reengage_legal_hold(self, registration_name: str, *, requester_id: str) -> Hold:
        """Put back the hold last released on ``registration_name`` (404 when
        none was, 409 when it is held): a new hold with the same reason."""
        _operator_only(requester_id)
        last = self._latest().get(registration_name)
        if last is None:
            raise not_held(registration_name)
        reason = last.reason
        hold = self._holds.place(registration_name, reason, str(requester_id))
        self._emit_placed(registration_name, reason, str(requester_id))
        return hold

    def is_released(self, registration_name: str) -> bool:
        """Whether the class was held and no longer is."""
        return registration_name in self.list_released()

    def list_released(self) -> List[str]:
        return sorted(
            name for name, hold in self._latest().items() if not hold.in_place
        )

    def _event(self, event_class: str, **fields: Any) -> Dict[str, Any]:
        """An audit event of this service, kept for good."""
        return {
            "event_class": event_class,
            **fields,
            "retention_policy": {
                "window": self._self_audit_policy.window,
                "archive_to": self._self_audit_policy.archive_to,
            },
        }

    def _emit_placed(self, name: str, reason: str, by: str) -> None:
        logger.warning("legal hold on %s placed by %s: %s", name, by, reason)
        if self._audit_emit is None:
            return
        try:
            self._audit_emit(
                self._event(
                    "retention_legal_hold_placed",
                    registration_name=name,
                    reason=reason,
                    requester_id=by,
                    placed_at=self._clock().isoformat(),
                )
            )
        except Exception:  # noqa: BLE001
            logger.error(
                "The legal hold on %s stands, but its audit event failed",
                name,
                exc_info=True,
            )

    # -- Archives --------------------------------------------------------------

    def archives(
        self,
        *,
        requester_id: str,
        class_name: Optional[str] = None,
        limit: int = MAX_LISTED,
    ) -> List[Dict[str, Any]]:
        """The newest archived files first: what each holds and must hash to."""
        _operator_only(requester_id)
        found = self._archives.listed(class_name, max(1, min(limit, MAX_LISTED)))
        return [archive.as_dict() for archive in found]

    def verify_archive(self, archive_id: str, *, requester_id: str) -> bool:
        """Whether an archived file is still what was stored: 404 for one
        never recorded, 503 when its store or key can't answer."""
        _operator_only(requester_id)
        try:
            intact = self._archives.verify(archive_id)
        except ArchiveDeleted as exc:
            raise _deleted() from exc
        except Exception as exc:
            logger.error("Archive %s can't be checked: %s", archive_id, _told(exc))
            raise HTTPException(
                status_code=503, detail=f"It can't be checked now: {_told(exc)}"
            ) from exc
        if intact is None:
            raise HTTPException(status_code=404, detail="No such archive")
        if not intact:
            logger.error("Archive %s is not what was stored", archive_id)
        return intact

    def restore_archive(
        self, archive_id: str, *, reason: str, requester_id: str
    ) -> Dict[str, Any]:
        """Put an archived file's rows back in their class's live store. ROOT
        itself only. The class must be held (409), or the next pass would
        archive and delete them again.

        A row is dropped when it names an account that is gone, unless a
        legal hold keeps that user's data, or when it cannot say whom it
        names: an erased person does not come back."""
        _root_itself_only(requester_id, "restores an archive")
        archive, rows = self._opened(archive_id)
        reg = self._registered(archive.class_name)
        if reg.restore is None:
            raise HTTPException(
                status_code=409, detail=f"{reg.name} has no way to restore rows"
            )
        with self._in_place() as (classes, held):
            if reg.name not in classes:
                raise HTTPException(
                    status_code=409,
                    detail=f"Place a legal hold on {reg.name} first: the next pass "
                    "would delete the rows again",
                )
            named = [reg.users_in(row) for row in rows]
            asked = frozenset(user for users in named if users for user in users)
            try:
                kept = self._accounts(asked) | held
            except Exception as exc:
                raise _cannot_tell("the accounts", exc) from exc
            back = [
                row
                for row, users in zip(rows, named)
                if users is not None and users <= kept
            ]
            about = self._about(archive, reason, requester_id)
            event_id = self._announce("retention_archive_restore", **about)
            try:
                restored = int(reg.restore(back)) if back else 0
            except Exception as exc:
                self._emit_failed(
                    "retention_archive_restore_failed", event_id, exc, **about
                )
                raise
        counts = {
            "rows": len(rows),
            "restored": restored,
            "dropped": len(rows) - len(back),
        }
        self._emit_done("retention_archive_restored", event_id, **about, **counts)
        return {"id": archive.id, "event_id": event_id, **counts}

    def delete_archive(
        self, archive_id: str, *, reason: str, requester_id: str
    ) -> Dict[str, Any]:
        """Delete an archived file for good; its record stays, closed. ROOT
        itself only. Refused (409) while its class is held, or while a row in
        it names a held user or cannot say whom it names. A file that cannot
        be read is not deleted (503): nothing says whose rows it has."""
        _root_itself_only(requester_id, "deletes an archive")
        archive, rows = self._opened(archive_id)
        reg = self._registered(archive.class_name)
        with self._in_place() as (classes, held):
            if reg.name in classes:
                raise HTTPException(
                    status_code=409, detail=f"{reg.name} is under a legal hold"
                )
            if any(reg.may_name(row, held) for row in rows):
                raise HTTPException(
                    status_code=409,
                    detail="It has rows of a user under a legal hold, or rows that "
                    "do not say whose they are while a user is held",
                )
            about = self._about(archive, reason, requester_id)
            event_id = self._announce("retention_archive_delete", **about)
            try:
                self._archives.delete(archive, reason, str(requester_id))
            except Exception as exc:
                self._emit_failed(
                    "retention_archive_delete_failed", event_id, exc, **about
                )
                raise HTTPException(
                    status_code=503,
                    detail=f"The deletion was not confirmed: {_told(exc)}",
                ) from exc
        self._emit_done("retention_archive_deleted", event_id, **about)
        return {"id": archive.id, "event_id": event_id, "deleted": True}

    def _opened(self, archive_id: str) -> Tuple[Archive, List[Dict[str, Any]]]:
        """An archive's record and rows: 404 for one never recorded, 409 for
        one deleted, 503 when the file can't be read or is not what was stored."""
        try:
            found = self._archives.read(archive_id)
        except ArchiveDeleted as exc:
            raise _deleted() from exc
        except Exception as exc:
            logger.error("Archive %s can't be read: %s", archive_id, _told(exc))
            raise HTTPException(
                status_code=503, detail=f"It can't be read now: {_told(exc)}"
            ) from exc
        if found is None:
            raise HTTPException(status_code=404, detail="No such archive")
        return found

    def _registered(self, class_name: str) -> RetentionRegistration:
        """409 for a class this app no longer registers: nothing says which
        of its columns name a user."""
        for reg in self._registrations:
            if reg.name == class_name:
                return reg
        raise HTTPException(
            status_code=409, detail=f"{class_name} is not registered in this app"
        )

    @contextmanager
    def _in_place(self) -> Iterator[InPlace]:
        """The holds in place, read under their lock; 503 when they can't be."""
        with ExitStack() as opened:
            try:
                self.record_declared_holds()
                in_place = opened.enter_context(self._holds.deleting())
            except Exception as exc:
                raise _cannot_tell("the legal holds", exc) from exc
            yield in_place

    def _about(self, archive: Archive, reason: str, by: str) -> Dict[str, Any]:
        return {
            "registration_name": archive.class_name,
            "archive_id": archive.id,
            "sha256": archive.sha256,
            "reason": reason,
            "requester_id": str(by),
        }

    def _announce(self, event_class: str, **fields: Any) -> str:
        """Audit what is about to be done, and give its event id. 503, and
        nothing is done, when that fails."""
        event_id = uuid.uuid4().hex
        payload = self._event(
            event_class,
            event_id=event_id,
            **fields,
            at=self._clock().isoformat(),
        )
        logger.warning("%s", json.dumps(payload, default=str))
        if self._audit_emit is not None:
            try:
                self._audit_emit(payload)
            except Exception as exc:
                logger.error("%s refused: its audit event failed", event_class)
                raise HTTPException(
                    status_code=503, detail="It could not be audited; nothing was done"
                ) from exc
        return event_id

    def _emit_done(self, event_class: str, event_id: str, **fields: Any) -> None:
        """Say how an announced act ended. It stands even if this fails."""
        if self._audit_emit is None:
            return
        try:
            self._audit_emit(self._event(event_class, event_id=event_id, **fields))
        except Exception:  # noqa: BLE001
            logger.error("%s (%s) was not audited", event_class, event_id)

    # -- The pass --------------------------------------------------------------

    def run_pass(self) -> List[RetentionPassReport]:
        """Walk every registration once. Returns one report per entry."""
        now = self._clock()
        reports: List[RetentionPassReport] = []
        unreadable: Optional[str] = None
        try:
            self.record_declared_holds()
        except Exception as exc:  # noqa: BLE001
            unreadable = f"legal holds: {exc!r}"
            logger.error(
                "Retention deletes nothing: the legal holds cannot be read",
                exc_info=True,
            )
        for reg in self._registrations:
            report = RetentionPassReport(name=reg.name, started_at=now)
            try:
                if unreadable is not None:
                    report.errors.append(unreadable)
                else:
                    self._run_one(reg, now, report)
            except Exception as exc:  # noqa: BLE001
                report.errors.append(repr(exc))
            report.finished_at = self._clock()
            reports.append(report)
            self._emit_self_audit(report)
        return reports

    def _unheld(
        self,
        reg: RetentionRegistration,
        rows: Sequence[Dict[str, Any]],
        report: RetentionPassReport,
        classes: FrozenSet[str],
        users: FrozenSet[str],
    ) -> List[Dict[str, Any]]:
        """The ``rows`` no hold keeps; the others are counted."""
        if reg.name in classes:
            report.skipped_due_to_legal_hold += len(rows)
            return []
        free = [row for row in rows if not reg.may_name(row, users)]
        report.skipped_due_to_user_hold += len(rows) - len(free)
        return free

    def _run_one(
        self,
        reg: RetentionRegistration,
        now: datetime,
        report: RetentionPassReport,
    ) -> None:
        cutoff = _cutoff_for(reg.policy, now)
        if cutoff is None:
            return

        try:
            rows = list(reg.expired_query(cutoff))
        except Exception as exc:  # noqa: BLE001
            report.errors.append(f"expired_query: {exc!r}")
            return

        if not rows:
            return
        try:
            with self._holds.deleting() as (classes, users):
                rows = self._unheld(reg, rows, report, classes, users)
        except Exception as exc:  # noqa: BLE001
            report.errors.append(f"legal holds: {exc!r}")
            return
        if not rows:
            return

        if not reg.policy.archives():
            self._delete_unheld(reg, rows, report)
            return
        # Each file's rows are deleted once it is stored and read back, before
        # the next: a failure keeps only the rows not yet archived.
        for batch in batches(rows):
            try:
                archive = self._archives.store(reg.name, batch)
            except Exception as exc:  # noqa: BLE001
                report.skipped_due_to_archive_failure = (
                    len(rows) - report.archived_count
                )
                report.errors.append(f"archive: {_told(exc)}")
                return
            report.archived_count += len(batch)
            report.archives.append({"id": archive.id, "sha256": archive.sha256})
            if not self._delete_unheld(reg, batch, report):
                # Archiving more would store again what stays.
                return

    def _delete_unheld(
        self,
        reg: RetentionRegistration,
        rows: Sequence[Dict[str, Any]],
        report: RetentionPassReport,
    ) -> bool:
        """Delete the ``rows`` no hold keeps; whether that went well. The
        holds are read again right before: archiving takes its time, and one
        placed meanwhile keeps its rows."""
        try:
            with self._holds.deleting() as (classes, users):
                rows = self._unheld(reg, rows, report, classes, users)
                if rows:
                    report.purged_count += int(reg.delete(rows))
        except Exception as exc:  # noqa: BLE001
            report.errors.append(f"delete: {exc!r}")
            return False
        return True

    def _emit_self_audit(self, report: RetentionPassReport) -> None:
        if self._audit_emit is None:
            return
        payload = self._event(
            "retention_pass",
            registration_name=report.name,
            archived_count=report.archived_count,
            purged_count=report.purged_count,
            skipped_due_to_legal_hold=report.skipped_due_to_legal_hold,
            skipped_due_to_user_hold=report.skipped_due_to_user_hold,
            skipped_due_to_archive_failure=report.skipped_due_to_archive_failure,
            archives=list(report.archives),
            started_at=report.started_at.isoformat() if report.started_at else None,
            finished_at=report.finished_at.isoformat() if report.finished_at else None,
            errors=list(report.errors),
        )
        try:
            self._audit_emit(payload)
        except Exception:  # noqa: BLE001
            # Audit-of-the-audit emission failure must not abort the pass.
            logger.warning(
                "RetentionService audit_emit failed for %s",
                report.name,
                exc_info=True,
            )


def make_retention_scheduled_service(
    *,
    service_id: str,
    interval_seconds: int,
    registrations: Iterable[RetentionRegistration],
    requester_id: str = "system",
    audit_emit: Optional[Callable[[Dict[str, Any]], None]] = None,
    state_store: Optional[Callable[..., Any]] = None,
    cron_expression: Optional[str] = None,
    cron_evaluator: Optional[Callable[..., Any]] = None,
    holds: Optional[Holds] = None,
    archives: Optional[Archives] = None,
):
    """Wrap a :class:`RetentionService` in a :class:`ScheduledService`.

    The returned instance honors ``cron_expression`` if given (with a
    cron evaluator), otherwise drains on a fixed ``interval_seconds``
    cadence (typically 24 * 60 * 60 for nightly). ``requester_id``
    defaults to ``"system"`` since retention is a system action; pass
    a different identifier when a deployment audits retention runs
    against a dedicated service-account user.

    The holds the code declares are recorded when the service starts, so a
    deploy that drops one before the first pass releases nothing.
    """
    from zephyrex.logic.AbstractService import ScheduledService

    inner = RetentionService(
        registrations, audit_emit=audit_emit, holds=holds, archives=archives
    )

    class _RetentionScheduled(ScheduledService):
        retention_service: RetentionService = inner

        def start(self) -> None:
            super().start()
            try:
                inner.record_declared_holds()
            except Exception:  # noqa: BLE001
                # The next pass tries again, and deletes nothing until it can.
                logger.error(
                    "The legal holds declared in code could not be recorded",
                    exc_info=True,
                )

        async def update(self) -> None:
            # Off the event loop: a pass reads, stores and deletes for long.
            await asyncio.to_thread(inner.run_pass)

    scheduled = _RetentionScheduled(
        requester_id=requester_id,
        service_id=service_id,
        interval_seconds=interval_seconds,
        cron_expression=cron_expression,
        cron_evaluator=cron_evaluator,
        state_store=state_store,
    )
    scheduled.retention_service = inner
    return scheduled


__all__ = [
    "LegalHoldReleaseUnaudited",
    "RetentionRegistration",
    "RetentionPassReport",
    "RetentionService",
    "make_retention_scheduled_service",
]
