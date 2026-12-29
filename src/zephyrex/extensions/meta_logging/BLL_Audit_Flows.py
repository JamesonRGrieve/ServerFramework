# SPDX-License-Identifier: AGPL-3.0-or-later
"""Audit entries for what an app's users do, written without each flow asking.

Two sources feed the audit log (SFO #122), in apps that loaded meta_logging:

- every record created, updated or deleted through a manager, by one AFTER
  hook on ``AbstractBLLManager``, which every manager inherits;
- sign-ins, refused sign-ins and new accounts, which run through no manager
  method, by an auth observer (``register_auth_observer``).

An entry names who acted, on which record, and which fields were given. It
never holds a field's value: an audit log that copied them would be a second
home for the personal data it is there to protect.

An entry is written once the change is committed, and a failure to write one
is logged and never undoes the change. A dry run writes none. A change refused
by an error leaves none either: an AFTER hook runs only on success.
``AUDIT_LOG_CHANGES=false`` turns the first source off, for an app whose
volume of writes makes a row for each too many.
"""

from typing import Any, Dict, Optional

from zephyrex.extensions.meta_logging.BLL_Meta_Logging import (
    AuditLogManager,
    AuditLogModel,
    SystemLogModel,
)
from zephyrex.lib.Environment import env_bool
from zephyrex.lib.Naming import snakecase
from zephyrex.lib.RequestContext import get_correlation_id
from zephyrex.logic.AbstractLogicManager import (
    AbstractBLLManager,
    HookContext,
    HookTiming,
    hook_bll,
)
from zephyrex.logic.BLL_Auth import register_auth_observer
from zephyrex.logic.RootAccess import root_id

AUDIT_CHANGES_ENV = "AUDIT_LOG_CHANGES"
# The log tables themselves: an entry about writing an entry would never end.
UNAUDITED_MODELS = frozenset({AuditLogModel.__name__, SystemLogModel.__name__})


def _loaded(model_registry: Any) -> bool:
    names = getattr(model_registry, "loaded_extension_names", None)
    return names is not None and "meta_logging" in names()


def _write(model_registry: Any, event: AuditLogModel.Create) -> None:
    AuditLogManager(
        requester_id=root_id(), model_registry=model_registry
    ).log_audit_event(event)


def _request_data(**data: Any) -> Dict[str, Any]:
    correlation_id = get_correlation_id()
    if correlation_id is not None:
        data["request_id"] = correlation_id
    return data


def audits_change(context: HookContext) -> bool:
    """Whether this manager call is a change to record: made in an app that
    loaded meta_logging, by a known requester, to anything but the logs, and
    not the inner half of an override that calls ``super()``."""
    manager = context.manager
    return (
        not context.via_super
        and _loaded(getattr(manager, "model_registry", None))
        and manager.optional_requester is not None
        and manager.Model.__name__ not in UNAUDITED_MODELS
        and env_bool(AUDIT_CHANGES_ENV, True)
    )


def _changed_id(context: HookContext) -> Optional[str]:
    if context.method_name == "create":
        changed = getattr(context.result, "id", None)
    else:
        changed = context.kwarg("id") or context.arg(0)
    return None if changed is None else str(changed)


def audit_change_hook(context: HookContext) -> None:
    """Record one record's creation, update or deletion."""
    manager = context.manager
    fields = sorted(name for name in context.kwargs if name != "id")
    _write(
        manager.model_registry,
        AuditLogModel.Create(
            user_id=str(manager.requester.id),
            action=context.method_name,
            resource_type=snakecase(manager.Model.__name__.removesuffix("Model")),
            resource_id=_changed_id(context),
            additional_data=_request_data(fields=fields),
        ),
    )


def audit_auth_event(
    event: str, user_id: Optional[str], ip_address: Optional[str], model_registry: Any
) -> None:
    """Record a sign-in (``login``), a refused one (``login_failed``; no user
    when the identifier names none) or a new account (``register``)."""
    if not _loaded(model_registry):
        return
    _write(
        model_registry,
        AuditLogModel.Create(
            user_id=user_id,
            action=event,
            resource_type="user",
            resource_id=user_id,
            ip_address=ip_address,
            success=event != "login_failed",
            additional_data=_request_data(),
        ),
    )


for _method in (
    AbstractBLLManager.create,
    AbstractBLLManager.update,
    AbstractBLLManager.delete,
):
    hook_bll(_method, timing=HookTiming.AFTER, priority=99, condition=audits_change)(
        audit_change_hook
    )
register_auth_observer("meta_logging", audit_auth_event)
