# SPDX-License-Identifier: AGPL-3.0-or-later
"""Stores kept for one part of the server.

An instance whose ``reserved_for`` setting names an extension is that
extension's alone: no cloud ability reads, writes, lists or deletes there,
whoever granted it and whatever the path. The mark is a row of the instance,
so every app on the database honours it, with nothing to set in each.

It covers the instance, not what lies behind it: another instance with the
same bucket still reaches the same files. Give a reserved store its own
bucket and its own credentials."""

from typing import Any, FrozenSet

from sqlalchemy import select

from zephyrex.extensions.AbstractExtensionProvider import InstanceSetting
from zephyrex.lib.ExtensionSlot import ExtensionSlot

RESERVED_KEY = "reserved_for"

# The stores that hold ``audit_retention``'s archives: kept apart even once
# someone clears their mark, wherever that extension is loaded. If it can't
# say, the call fails: no store is reached.
archive_stores_slot: ExtensionSlot[[Any], FrozenSet[str]] = ExtensionSlot(
    "cloud.archive_stores"
)

RESERVED_FOR = InstanceSetting(
    RESERVED_KEY,
    "The one extension that may use this store, such as audit_retention "
    "(empty: any cloud ability may)",
    optional=True,
)


def reserved_instances(model_registry: Any) -> FrozenSet[str]:
    """The ids of the instances marked for one extension, and of those that
    hold archives."""
    holding = archive_stores_slot.call_or(frozenset(), model_registry)
    from zephyrex.logic.BLL_Providers import ProviderInstanceSettingModel
    from zephyrex.logic.RootAccess import db_for

    db = db_for(ProviderInstanceSettingModel, model_registry)
    session = model_registry.DB.session()
    try:
        rows = session.execute(
            select(db.provider_instance_id).where(
                db.key == RESERVED_KEY,
                db.value.is_not(None),
                db.value != "",
                db.deleted_at.is_(None),
            )
        )
        return holding | {str(instance_id) for (instance_id,) in rows}
    finally:
        session.close()
