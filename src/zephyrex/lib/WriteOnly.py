# SPDX-License-Identifier: AGPL-3.0-or-later
"""A write-only field (``Field(exclude=True)``) is never queried by a client.

No response carries one (it is left out of every dump), but a query that
names one still answers through the rows it returns: ``?key_hash__sw=ab``
returns a row only when the stored hash starts with ``ab``, so a value is
read out a prefix at a time, and a sort on one orders rows by it. A filter
or sort on a write-only field is therefore refused (422), like an unknown
field, at the REST routes and in the manager, whatever path reached them
(LIST query, POST /search body, an in-process call).

Equality lookups by the server itself (``DB.list(token_hash=...)``, a
manager called with a plain value) are not queries a client can shape: the
LIST query model and the GraphQL filter inputs have no write-only fields.
"""

from functools import lru_cache
from typing import Any, FrozenSet, Hashable, Iterable, Optional, Type, cast

from fastapi import HTTPException


def write_only_fields(model: Optional[Type[Any]]) -> FrozenSet[str]:
    """The names of ``model``'s write-only fields (empty for no model)."""
    # lru_cache's wrapper takes Hashable arguments; a class is one.
    return _write_only_fields(cast(Hashable, model))


@lru_cache(maxsize=None)
def _write_only_fields(model: Any) -> FrozenSet[str]:
    fields = getattr(model, "model_fields", None) or {}
    return frozenset(name for name, info in fields.items() if info.exclude is True)


def refuse_write_only(
    model: Optional[Type[Any]], names: Iterable[str], context: str
) -> None:
    """422 when any of ``names`` is a write-only field of ``model``:
    ``context`` says how it was used ("filter", "sort_by", "projection")."""
    named = sorted(set(names) & write_only_fields(model))
    if named:
        raise HTTPException(
            status_code=422,
            detail={
                "error": f"Write-only fields cannot be used in {context}: {named}",
                "context": context,
                "invalid_fields": named,
            },
        )
