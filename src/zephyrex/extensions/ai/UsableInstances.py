# SPDX-License-Identifier: AGPL-3.0-or-later
"""A provider instance a user may use now: one rule, for every caller.

Fine-tuning accounts, an agent's pinned instances and the local models each
resolved "a usable instance of this user's" by hand, with their own 404,
403 and "disabled" wording and their own rule for which rows were live (a
lookup as ROOT also returns soft-deleted ones). They resolve it here.

- :func:`usable_instance` raises: 404 when the requester cannot see the
  instance or it, or its provider, is deleted; 403 under ``spend`` without
  edit or execute (use) access; "disabled"; "not a <capability> account".
- :func:`usable_instances` keeps, in order, the ones that would not have
  raised one of those.

Callers keep only their own extra rules on top."""

from typing import Any, Iterable, List, Optional, Sequence, Tuple, Type

from fastapi import HTTPException

from zephyrex.database.StaticPermissions import PermissionType, user_has_permission
from zephyrex.extensions.ExternalErrors import InvalidInputExternalError
from zephyrex.logic.AbstractLogicManager.ownership import server_side
from zephyrex.logic.BLL_Providers import (
    ProviderInstanceManager,
    ProviderInstanceModel,
    ProviderManager,
)

USE = (PermissionType.EDIT, PermissionType.EXECUTE)


def holds(
    model_registry: Any,
    requester_id: str,
    record_cls: Any,
    record_id: str,
    *levels: PermissionType,
) -> bool:
    """Whether ``requester_id`` holds any of ``levels`` on the record. ROOT
    and SYSTEM hold every level."""
    if server_side(requester_id):
        return True
    base = model_registry.DB.manager.Base
    session = model_registry.DB.session()
    try:
        return any(
            user_has_permission(
                requester_id,
                record_cls.DB(base),
                record_id,
                session,
                level,
                declarative_base=base,
            )
            for level in levels
        )
    finally:
        session.close()


def _default_providers() -> Sequence[Any]:
    from zephyrex.extensions.ai.EXT_AI import EXT_AI

    return list(EXT_AI.providers)


def usable_instance(
    model_registry: Any,
    requester_id: str,
    instance_id: str,
    *,
    capability: Optional[str] = None,
    spend: bool = False,
    providers: Optional[Iterable[Any]] = None,
) -> Tuple[Type[Any], ProviderInstanceModel]:
    """The provider class serving ``instance_id`` and the live instance,
    once ``requester_id`` may use it: see the module's rules. ``providers``
    are the classes it may be one of (the AI extension's by default);
    ``capability`` an ability its class must offer."""
    # 404 for an instance the requester cannot see.
    ProviderInstanceManager(
        model_registry=model_registry, requester_id=requester_id
    ).get(id=instance_id)
    if spend and not holds(
        model_registry, requester_id, ProviderInstanceModel, instance_id, *USE
    ):
        raise HTTPException(
            status_code=403, detail="Not authorized to use this account"
        )
    # Live rows only: the requester's own read above returns soft-deleted
    # rows when the requester is ROOT.
    instance = ProviderInstanceModel.model_validate(
        ProviderInstanceManager.trusted(model_registry).get(id=instance_id),
        from_attributes=True,
    )
    if instance.enabled is False:
        raise InvalidInputExternalError("This account is disabled")
    provider = ProviderManager.trusted(model_registry).get(id=instance.provider_id)
    kind = capability or "usable"
    for candidate in providers if providers is not None else _default_providers():
        if candidate.name != provider.name:
            continue
        if capability is not None and capability not in candidate._abilities:
            break
        return candidate, instance
    raise InvalidInputExternalError(f"{instance_id} is not a {kind} account")


def usable_instances(
    model_registry: Any,
    requester_id: str,
    instance_ids: Iterable[str],
    *,
    capability: Optional[str] = None,
    spend: bool = False,
    providers: Optional[Iterable[Any]] = None,
) -> List[Tuple[Type[Any], ProviderInstanceModel]]:
    """Those of ``instance_ids`` that :func:`usable_instance` would return,
    in order; any other error still raises."""
    candidates = list(providers) if providers is not None else None
    usable = []
    for instance_id in instance_ids:
        try:
            usable.append(
                usable_instance(
                    model_registry,
                    requester_id,
                    instance_id,
                    capability=capability,
                    spend=spend,
                    providers=candidates,
                )
            )
        except HTTPException as error:
            if error.status_code not in (403, 404):
                raise
        except InvalidInputExternalError:
            continue
    return usable
