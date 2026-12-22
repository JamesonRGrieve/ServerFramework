# SPDX-License-Identifier: AGPL-3.0-or-later
"""One transaction across several manager writes.

Every manager owns its own session and every entity write commits, so two
manager writes are two transactions: a crash between them leaves the first
standing. ``DatabaseManager.unit_of_work()`` puts them in one::

    with registry.database_manager.unit_of_work():
        TermsManager(...).delete(...)
        AgreementManager(...).delete(...)
    # committed on a clean exit, rolled back (and re-raised) on an error

How it works: the unit holds one primary connection with an outer
transaction open. Every sync session the database manager hands out while
it is open (``get_session``, ``manager.db``, ``get_db``) is bound to that
connection with ``join_transaction_mode="create_savepoint"``, so a manager's
own ``commit()`` only releases a savepoint. Reads inside the unit go to the
same connection, so they see its writes, and never to a read replica.

- **Nesting.** A unit opened inside another is a SAVEPOINT of it. If its
  block raises, its writes roll back and the exception propagates; the outer
  unit carries on if the caller catches it. Only the outermost unit commits.
- **Scope.** A unit is held in a context variable, so other requests never
  see it, and it belongs to the thread that opened it: a session requested
  from another thread while it is open (a context copied into a thread pool)
  raises rather than putting two threads on one connection.
- **Lent to bridged work.** While the thread that opened a unit is blocked
  driving a coroutine to its end (``_cache_sync_run`` with no timeout, or
  run on that thread itself), the unit is lent (:func:`lent_units`): the
  coroutine, and the threads it hands work to with a copied context, join
  the unit from any thread, as one sync caller's work would. An eraser that
  awaits an ability inside its unit is the case: without the loan its first
  session on a provider's worker thread raised. The bridged work runs one
  step at a time, as the caller would; work it leaves running after it
  returns (a task it spawned) is refused again once the loan ends. A bridge
  with a timeout lends nothing, since its caller may go on without it: its
  work runs outside the unit.
- **After commit only.** AFTER hooks, and any ``after_commit`` callback, run
  once the outermost unit has committed, in order; a rollback drops them
  (listed in ``dropped``). A nested unit's callbacks pass to its parent when
  it succeeds. A callback that fails after the commit cannot undo it: it is
  logged as an error.
- **Sync only.** No manager write uses an async session, and an async
  session cannot join the unit's connection: asking for one while a unit is
  open raises instead of silently opening a second transaction.
- **Request end.** A unit still open when its HTTP request ends (a
  generator dependency that never resumed, a leaked context) is rolled back
  and logged as an ERROR; it is never committed.
- **Long units.** A unit open longer than ``DATABASE_UNIT_OF_WORK_WARN_SECONDS``
  (default 5) logs a warning when it ends: on SQLite it held the only write
  lock that long, and on PostgreSQL its row locks.

``DatabaseManager.rollback_scope()`` (the CLI's dry run) is a unit that
always rolls back, held on the database manager itself rather than in a
context variable, so every thread's sessions join it. Its AFTER hooks are
recorded in ``skipped_hooks`` and never run.
"""

from __future__ import annotations

import contextlib
import contextvars
import threading
import time
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    Dict,
    Iterator,
    List,
    Optional,
    Tuple,
)

from sqlalchemy.orm import Session, sessionmaker

from zephyrex.lib.Logging import logger

if TYPE_CHECKING:
    from sqlalchemy.engine import Connection

# ``Session.info`` keys. A dry run's sessions carry ROLLBACK_SCOPE_INFO (a
# commit there only releases a savepoint of a transaction that will roll
# back); a committing unit's carry UNIT_OF_WORK_INFO.
ROLLBACK_SCOPE_INFO = "rollback_scope"
UNIT_OF_WORK_INFO = "unit_of_work"

WARN_SECONDS_SETTING = "DATABASE_UNIT_OF_WORK_WARN_SECONDS"
WARN_SECONDS_DEFAULT = 5.0

# The open units of this context, innermost last, by database manager id.
_units: contextvars.ContextVar[Optional[Dict[int, "UnitOfWork"]]] = (
    contextvars.ContextVar("zephyrex_units_of_work", default=None)
)


def warn_seconds() -> float:
    from zephyrex.lib.Environment import env

    raw = (env(WARN_SECONDS_SETTING) or "").strip()
    try:
        seconds = float(raw) if raw else WARN_SECONDS_DEFAULT
    except ValueError:
        return WARN_SECONDS_DEFAULT
    return seconds if seconds > 0 else WARN_SECONDS_DEFAULT


class UnitOfWork:
    """An open unit of work (see the module doc). ``after_commit(fn)``
    queues ``fn`` to run once the outermost unit commits."""

    def __init__(
        self,
        connection: "Connection",
        transaction: Any,
        *,
        parent: Optional["UnitOfWork"] = None,
        commit: bool = True,
    ) -> None:
        self.connection = connection
        self.transaction = transaction
        self.parent = parent
        self.commits: bool = commit and (parent is None or parent.commits)
        self.thread_id = threading.get_ident()
        # Bridges this unit is lent to (:func:`lent_units`): while above
        # zero, sessions for it may be opened from any thread.
        self.lent = 0
        self.opened_at = time.monotonic()
        info = {ROLLBACK_SCOPE_INFO: True} if not self.commits else {}
        info[UNIT_OF_WORK_INFO] = True
        self.session_factory = sessionmaker(
            bind=connection,
            join_transaction_mode="create_savepoint",
            autoflush=False,
            expire_on_commit=False,
            info=info,
        )
        self.sessions: List[Session] = []
        self._owner_sessions: Dict[int, Session] = {}
        self.callbacks: List[Tuple[str, Callable[[], Any]]] = []
        self.dropped: List[str] = []
        self.skipped_hooks: List[str] = []
        self.wrote = False
        self.state = "open"
        # The outermost unit's way to give its connection back (restore
        # SQLite's isolation level, close): set by the database manager.
        self._release: Optional[Callable[[], None]] = None

    # -- sessions ---------------------------------------------------------

    def check_thread(self) -> None:
        if self.lent == 0 and threading.get_ident() != self.thread_id:
            raise RuntimeError(
                f"A unit of work is bound to the thread that opened it "
                f"({self.thread_id}); a session cannot be opened for it "
                f"from thread {threading.get_ident()}"
            )

    def track(self, session: Session) -> None:
        self.sessions.append(session)

    def session_for(self, owner: Any, make: Callable[[], Session]) -> Session:
        """The session ``owner`` (a manager) uses while this unit is open:
        one per owner, made by ``make`` on first use."""
        session = self._owner_sessions.get(id(owner))
        if session is None:
            session = make()
            self._owner_sessions[id(owner)] = session
        return session

    # -- after commit -----------------------------------------------------

    def after_commit(self, fn: Callable[[], Any], label: str = "") -> None:
        """Run ``fn`` after the outermost unit commits; dropped on rollback."""
        self.callbacks.append((label or getattr(fn, "__qualname__", repr(fn)), fn))

    # -- ending -----------------------------------------------------------

    def in_transaction(self) -> bool:
        """For the request scope: an open unit is a transaction left open."""
        return self.state == "open"

    def close(self) -> None:
        """Called by the request scope for a unit its request left open:
        roll it back, never commit."""
        if self.state != "open":
            return
        logger.error(
            "A unit of work was still open when its request ended; "
            "rolled back, not committed"
        )
        self._end(commit=False)
        self.release()

    def release(self) -> None:
        """Give the outermost unit's connection back, once."""
        release, self._release = self._release, None
        if release is not None:
            try:
                release()
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"Releasing a unit of work's connection failed: {exc}")

    def _close_sessions(self) -> None:
        for session in self.sessions:
            try:
                session.close()
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"Closing a unit of work's session failed: {exc}")
        self.sessions.clear()
        self._owner_sessions.clear()

    def _end(self, *, commit: bool) -> None:
        self._close_sessions()
        # A nested unit's clean exit releases its savepoint whatever its
        # outermost unit will do: inside a rollback scope (commits False)
        # its writes must stay visible until the scope rolls them all back.
        # Only an outermost unit that does not commit rolls back on a clean
        # exit.
        committing = commit and (self.commits or self.parent is not None)
        try:
            if committing:
                self.transaction.commit()
            else:
                self.transaction.rollback()
        finally:
            self.state = "committed" if committing else "rolled_back"
        if not committing:
            self.dropped.extend(label for label, _ in self.callbacks)
            if self.dropped and self.commits:
                logger.info(
                    "A unit of work rolled back; dropped its after-commit "
                    f"work: {', '.join(self.dropped)}"
                )
            self.callbacks.clear()
        elif self.parent is not None:
            # A savepoint released: its work stands or falls with the parent.
            self.parent.callbacks.extend(self.callbacks)
            self.parent.wrote = self.parent.wrote or self.wrote
            self.callbacks.clear()
        open_for = time.monotonic() - self.opened_at
        if self.parent is None and open_for > warn_seconds():
            logger.warning(
                f"A unit of work was open for {open_for:.1f}s "
                f"(over {WARN_SECONDS_SETTING}={warn_seconds():g})"
            )

    def run_callbacks(self) -> None:
        """Run the queued after-commit work, in order. A failure is logged:
        the commit it follows stands."""
        callbacks, self.callbacks = self.callbacks, []
        for label, fn in callbacks:
            try:
                fn()
            except Exception as exc:  # noqa: BLE001
                logger.error(f"After-commit work {label} failed: {exc}")


def current_unit(manager: Any) -> Optional[UnitOfWork]:
    """The innermost unit of work this context has open on ``manager``."""
    units = _units.get()
    return units.get(id(manager)) if units else None


@contextlib.contextmanager
def lent_units() -> Iterator[None]:
    """Lend this context's open units for the block (see the module doc):
    for a caller that stays blocked until the work it drives has ended."""
    units = [unit for unit in (_units.get() or {}).values() if unit.state == "open"]
    for unit in units:
        unit.lent += 1
    try:
        yield
    finally:
        for unit in units:
            unit.lent -= 1


def push_unit(manager: Any, unit: UnitOfWork) -> "contextvars.Token[Any]":
    units = dict(_units.get() or {})
    units[id(manager)] = unit
    return _units.set(units)


def pop_unit(token: "contextvars.Token[Any]") -> None:
    try:
        _units.reset(token)
    except ValueError:
        # Finalised from another context (a unit its request abandoned,
        # closed at the request's end and collected later): nothing to undo.
        pass


class RollbackScope(UnitOfWork):
    """An open :meth:`DatabaseManager.rollback_scope` (a dry run): a unit
    that always rolls back, whose AFTER hooks are listed in
    ``skipped_hooks`` (``Manager.method: hook``) and never run."""

    def __init__(self, connection: "Connection", transaction: Any) -> None:
        super().__init__(connection, transaction, commit=False)
