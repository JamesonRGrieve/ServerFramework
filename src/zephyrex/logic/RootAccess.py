# SPDX-License-Identifier: AGPL-3.0-or-later
"""Server-side reads and writes as ROOT, live rows only.

Code that has already checked access itself (a provider, a sweep, an
eraser) reads and writes as ROOT. ROOT's own reads are audit reads: they
return soft-deleted rows. Extension after extension wrapped that in the same
private helpers (``_root()``, ``_rows``, ``_delete``, ``_set`` ...) and wrote
``deleted_at IS NULL`` by hand; one missed filter counted a deleted seat or
published a deleted person. These helpers do it once, on the framework's own
``live_reads()`` (what ``AbstractBLLManager.trusted`` uses), so a tombstone
never comes back::

    from zephyrex.logic.RootAccess import db_for, live_rows

    Seat = db_for(SeatModel, model_registry)
    seats = live_rows(SeatModel, model_registry, Seat.user_id == user_id)

Filters can also be built from the database class with ``where=``, as the
extensions' own helpers took them::

    seats = live_rows(SeatModel, model_registry, where=lambda db: [db.user_id == user_id])

For an audit that must see deleted rows, read as ``root_id()`` yourself.
"""

from __future__ import annotations

from typing import Any, Callable, List, Optional, Type, TypeVar

from zephyrex.database.AbstractDatabaseEntity import live_reads
from zephyrex.lib.Environment import env

ModelT = TypeVar("ModelT")

#: Builds filters from the model's database class:
#: ``where=lambda db: [db.user_id == user_id]``.
Where = Callable[[Any], List[Any]]


def root_id() -> str:
    """ROOT's user id."""
    return str(env("ROOT_ID"))


def db_for(model: Any, model_registry: Any) -> Any:
    """The database class of ``model`` in this registry, for building filter
    expressions (``db_for(SeatModel, registry).user_id == user_id``)."""
    return model.DB(model_registry.DB.manager.Base)


def _filters(db: Any, filters: tuple, where: Optional[Where]) -> List[Any]:
    """``filters`` and what ``where(db)`` builds, together."""
    combined = list(filters)
    if where is not None:
        combined.extend(where(db) or [])
    return combined


def live_rows(
    model: Type[ModelT],
    model_registry: Any,
    *filters: Any,
    where: Optional[Where] = None,
    order_by: Optional[List[Any]] = None,
    limit: Optional[int] = None,
) -> List[ModelT]:
    """Every live (not soft-deleted) row of ``model`` matching ``filters``
    and ``where(db)``, read as ROOT, as ``model`` instances."""
    db = db_for(model, model_registry)
    with live_reads():
        found = db.list(
            requester_id=root_id(),
            model_registry=model_registry,
            filters=_filters(db, filters, where),
            order_by=order_by,
            limit=limit,
            return_type="dto",
            override_dto=model,
        )
    return list(found or [])


def live_row(
    model: Type[ModelT],
    model_registry: Any,
    *filters: Any,
    where: Optional[Where] = None,
) -> Optional[ModelT]:
    """The first live row of ``model`` matching ``filters`` and ``where``,
    or None."""
    found = live_rows(model, model_registry, *filters, where=where, limit=1)
    return found[0] if found else None


def create_as(
    model: Type[ModelT], model_registry: Any, requester_id: str, **fields: Any
) -> ModelT:
    """A new ``model`` row, created by (and recorded as created by)
    ``requester_id``, with no permission check beyond the database layer's."""
    created: ModelT = db_for(model, model_registry).create(
        requester_id=requester_id,
        model_registry=model_registry,
        return_type="dto",
        override_dto=model,
        **fields,
    )
    return created


def root_update(
    model: Type[ModelT], model_registry: Any, row_id: str, **fields: Any
) -> ModelT:
    """``row_id``'s live row of ``model`` with ``fields`` written, as ROOT.
    A deleted or missing row is a 404, as for any other requester."""
    with live_reads():
        updated: ModelT = db_for(model, model_registry).update(
            requester_id=root_id(),
            model_registry=model_registry,
            id=row_id,
            new_properties=fields,
            return_type="dto",
            override_dto=model,
        )
    return updated


def root_delete(
    model: Any, model_registry: Any, *filters: Any, where: Optional[Where] = None
) -> int:
    """Soft-delete every live row of ``model`` matching ``filters`` and
    ``where`` (at least one filter between them: an empty match never means
    "all"), as ROOT; how many."""
    db = db_for(model, model_registry)
    combined = _filters(db, filters, where)
    if not combined:
        raise ValueError("root_delete needs a filter; it never deletes every row")
    rows = live_rows(model, model_registry, *combined)
    for row in rows:
        db.delete(requester_id=root_id(), model_registry=model_registry, id=row.id)
    return len(rows)
