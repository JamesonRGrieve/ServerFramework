# SPDX-License-Identifier: AGPL-3.0-or-later
"""A provider instance a user may use now, among the AI extension's providers.

The rule lives in ``logic/BLL_Providers`` (:func:`usable_instance`,
:func:`usable_instances`, :func:`holds_instance`), one for every caller;
these default ``providers`` to the AI extension's. Callers keep only their
own extra rules on top."""

from typing import Any, Iterable, List, Optional, Sequence, Tuple

from zephyrex.database.StaticPermissions import PermissionType, user_has_permission
from zephyrex.logic import BLL_Providers
from zephyrex.logic.AbstractLogicManager.ownership import server_side
from zephyrex.logic.BLL_Providers import ProviderInstanceModel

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
    if record_cls is ProviderInstanceModel:
        return BLL_Providers.holds_instance(
            model_registry, requester_id, record_id, *levels
        )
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
) -> Tuple[Any, ProviderInstanceModel]:
    """:func:`BLL_Providers.usable_instance`, among the AI extension's
    providers unless ``providers`` names others."""
    return BLL_Providers.usable_instance(
        model_registry,
        requester_id,
        instance_id,
        providers=list(providers) if providers is not None else _default_providers(),
        capability=capability,
        spend=spend,
    )


def usable_instances(
    model_registry: Any,
    requester_id: str,
    instance_ids: Iterable[str],
    *,
    capability: Optional[str] = None,
    spend: bool = False,
    providers: Optional[Iterable[Any]] = None,
) -> List[Tuple[Any, ProviderInstanceModel]]:
    """:func:`BLL_Providers.usable_instances`, among the AI extension's
    providers unless ``providers`` names others."""
    return BLL_Providers.usable_instances(
        model_registry,
        requester_id,
        instance_ids,
        providers=list(providers) if providers is not None else _default_providers(),
        capability=capability,
        spend=spend,
    )
