# SPDX-License-Identifier: AGPL-3.0-or-later
"""Right to erasure on account deletion.

Extensions register an eraser for the data they hold about a user
(``register_eraser``). With the privacy extension enabled, every account
deletion runs every eraser, whoever deletes it:

* Through ``UserManager.delete`` (an account deleting itself, or ROOT or
  SYSTEM deleting one: admin tooling, SCIM deprovisioning) the erasers run
  first: after the request's If-Match on the account has been checked, so
  a stale request erases nothing, and before the account goes, so a failed
  eraser stops the deletion and it can simply be tried again (erasers are
  idempotent). A user deleting someone else's account is refused by the
  delete itself, and erases nothing.
* Any other deletion reported through ``account_deleted`` runs them after
  the account is gone; a failure there is logged, the account staying
  deleted.
"""

from contextvars import ContextVar
from datetime import datetime, timezone
from typing import Any, Callable, Dict, FrozenSet, List, Set

from fastapi import HTTPException

from zephyrex.extensions.privacy.BLL_PII import ErasureOrchestrator, ErasureReport
from zephyrex.extensions.privacy.Retention import (
    FOREVER,
    IMMEDIATE,
    OFF,
    Due,
    configuration_problems,
    due_from,
    erasure_mode,
    retention_for,
)
from zephyrex.lib.Logging import logger

# The core's own sign-in eraser: the account's credentials.
CREDENTIALS = "credentials"

# name -> eraser(user_id, model_registry), in registration order.
_ERASERS: Dict[str, Callable[[str, Any], None]] = {}
# The erasers that sign the account out (its sessions): they run only once
# every other has succeeded, so an account kept after a failed erasure stays
# signed in to try again.
_SIGNING_OUT: Set[str] = set()

_HOOKED = False
# The accounts this context erased before deleting them: the deletion's
# after-event then has nothing left to erase.
_ERASED_FIRST: ContextVar[FrozenSet[str]] = ContextVar(
    "privacy_erased_first", default=frozenset()
)


def register_eraser(
    name: str, fn: Callable[[str, Any], None], *, signs_out: bool = False
) -> None:
    """Erase extension ``name``'s data about a user when their account is
    deleted, in an app that loaded ``name``.

    ``fn(user_id, model_registry)`` must be idempotent and runs as part of
    the deletion; erasers run in reverse registration order, so an
    extension that depends on another (and so registers after it) erases
    first. One that ``signs_out`` (ends the account's sessions) runs after
    all the others, and only when they all succeeded."""
    _ERASERS[name] = fn
    if signs_out:
        _SIGNING_OUT.add(name)
    else:
        _SIGNING_OUT.discard(name)


def registered_erasers() -> Dict[str, Callable[[str, Any], None]]:
    """Every registered eraser, by name (process-wide)."""
    return dict(_ERASERS)


def erase_credentials(user_id: str, model_registry: Any) -> None:
    """The account's own credentials (its password hash), which the core
    keeps and no extension owns: deleted with the account. Safe to run twice."""
    from zephyrex.lib.Environment import env
    from zephyrex.logic.BLL_Auth.user import UserCredentialModel

    root_id = env("ROOT_ID")
    CredentialDB = UserCredentialModel.DB(model_registry.DB.manager.Base)
    rows = (
        CredentialDB.list(
            requester_id=root_id,
            model_registry=model_registry,
            filters=[
                CredentialDB.user_id == user_id,
                CredentialDB.deleted_at.is_(None),
            ],
            return_type="dto",
            override_dto=UserCredentialModel,
        )
        or []
    )
    for row in rows:
        CredentialDB.delete(
            requester_id=root_id, model_registry=model_registry, id=row.id
        )


def sign_in_erasers() -> List[str]:
    """The erasers that sign an account out: never kept back."""
    return [CREDENTIALS, *sorted(_SIGNING_OUT)]


def check_configuration() -> None:
    """Refuse to boot on erasure settings that do not fit the erasers
    registered (a typo must never erase what a law says to keep)."""
    from zephyrex import ExtensionLoadError

    problems = configuration_problems([CREDENTIALS, *_ERASERS], sign_in_erasers())
    if problems:
        raise ExtensionLoadError("privacy: " + "; ".join(problems))


def erase_user(user_id: str, model_registry: Any) -> ErasureReport:
    """Run, for ``user_id``, the erasers of the extensions loaded into
    ``model_registry``'s app (a registration is process-wide; another app in
    the process may not have loaded the extension). When they all succeed,
    the account's sign-in records go last: the erasers that sign it out,
    then its credentials.

    A data eraser that retention keeps back (``retention_for``), or every
    one while the user is under a legal hold, is skipped and recorded as
    pending (the report's ``retained``); with ``PRIVACY_ERASURE=off`` none
    runs and none is recorded. Sign-in records always go."""
    loaded = model_registry.loaded_extension_names()
    # The settings and records are privacy's: only in an app that loaded it.
    mode = erasure_mode() if "privacy" in loaded else IMMEDIATE
    records = mode != OFF and "privacy" in loaded
    if records:
        from zephyrex.extensions.privacy.BLL_Retention import (
            active_hold,
            record_pending,
        )
    held = records and active_hold(model_registry, user_id) is not None
    now = datetime.now(timezone.utc)
    data, sign_in = ErasureOrchestrator(), ErasureOrchestrator()
    sign_in.register_extension_eraser(
        CREDENTIALS, _bound(erase_credentials, model_registry)
    )
    retained: Dict[str, Due] = {}
    for name, fn in _ERASERS.items():
        if name not in loaded:
            continue
        if name in _SIGNING_OUT:
            sign_in.register_extension_eraser(name, _bound(fn, model_registry))
            continue
        if mode == OFF:
            retained[name] = FOREVER
            continue
        keep = retention_for(name, user_id) if records else None
        if keep is None and not held:
            data.register_extension_eraser(name, _bound(fn, model_registry))
        else:
            retained[name] = due_from(keep, now)
    report = data.erase_user(user_id)
    report.retained = retained
    if not report.succeeded:
        return report
    last = sign_in.erase_user(user_id)
    report.erased_extensions.extend(last.erased_extensions)
    report.failed_extensions.update(last.failed_extensions)
    if report.succeeded and retained:
        if records:
            record_pending(model_registry, user_id, retained)
        logger.info(
            "Erasure of %s kept back%s: %s",
            user_id,
            " (legal hold)" if held else "",
            {name: str(due) for name, due in retained.items()},
        )
    return report


def _bound(
    fn: Callable[[str, Any], None], model_registry: Any
) -> Callable[[str], None]:
    """``fn`` for one app: the orchestrator calls erasers with the user id
    alone. Each eraser runs in a unit of work of its own: one that fails
    leaves its extension's rows as they were, and never undoes another
    extension's finished erasure (one unit around the whole erase would also
    hold SQLite's only write lock for all of it)."""

    def erase(user_id: str) -> None:
        with model_registry.database_manager.unit_of_work():
            fn(user_id, model_registry)

    return erase


def _erase_before_deleting(context: Any) -> None:
    from zephyrex.lib.Preconditions import check_route_record
    from zephyrex.logic.AbstractLogicManager.ownership import server_side

    manager = context.manager
    me = str(manager.requester.id)
    target = str(
        context.kwargs.get("id") or (context.args[0] if context.args else None) or me
    )
    if target != me and not server_side(me):
        return  # The delete refuses a user deleting someone else (403).
    check_route_record(manager, target)
    report = erase_user(target, manager.model_registry)
    if not report.succeeded:
        logger.error("Erasure failed for %s: %s", target, report.failed_extensions)
        whose = "Your data" if target == me else "The account's data"
        raise HTTPException(
            status_code=500,
            detail=f"{whose} could not all be erased, so the account was kept. Try again.",
        )
    _ERASED_FIRST.set(_ERASED_FIRST.get() | {target})


def _erase_after_deleting(user_id: str, model_registry: Any) -> None:
    """Erase an account deleted without the manager's before-hook (one
    erased first in this context is skipped: it was erased already)."""
    first = _ERASED_FIRST.get()
    if user_id in first:
        _ERASED_FIRST.set(first - {user_id})
        return
    report = erase_user(user_id, model_registry)
    if not report.succeeded:
        logger.error(
            "Erasure after deleting %s failed (the account stays deleted; "
            "erasers are idempotent, so re-run erase_user): %s",
            user_id,
            report.failed_extensions,
        )


def hook_account_deletion() -> None:
    """Run the erasers on every account deletion (once per process): before
    one through ``UserManager.delete``, after any other."""
    global _HOOKED
    if _HOOKED:
        return
    from zephyrex.logic.AbstractLogicManager import HookTiming, hook_bll
    from zephyrex.logic.BLL_Auth import UserManager, on_account_deleted

    hook_bll(UserManager.delete, timing=HookTiming.BEFORE, priority=10)(
        _erase_before_deleting
    )
    on_account_deleted(_erase_after_deleting)
    _HOOKED = True
