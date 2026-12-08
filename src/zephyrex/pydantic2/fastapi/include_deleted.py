# SPDX-License-Identifier: AGPL-3.0-or-later
"""``include_deleted`` on the generated read routes: ROOT's tombstones.

Every read is live, ROOT's included (SF Data, 29f74904). A ROOT admin
client that needs soft-deleted rows asks with ``include_deleted=true`` on
``GET /<resource>``, ``GET /<resource>/{id}`` or ``POST /<resource>/search``.
The read then runs inside ``audit_reads()`` and each returned record carries
its ``deleted_at`` and ``deleted_by_user_id``. Anyone else asking gets 403;
``false`` or no parameter reads as before.
"""

import functools
import inspect
import json
from typing import Any, Callable, Dict, List

from fastapi import HTTPException, Query, status
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse

INCLUDE_DELETED = "include_deleted"
ROOT_ONLY = "include_deleted is for ROOT only"
TOMBSTONE_FIELDS = ("deleted_at", "deleted_by_user_id")

_DESCRIPTION = (
    "ROOT only: include soft-deleted records, each with its deleted_at and "
    "deleted_by_user_id. Anyone else passing true is refused (403)."
)


def require_root(manager: Any) -> None:
    """Refuse ``include_deleted`` to anyone but ROOT."""
    from zephyrex.database.StaticPermissions import is_root_id

    requester = getattr(manager, "requester", None)
    requester_id = getattr(requester, "id", None)
    if not requester_id or not is_root_id(str(requester_id)):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=ROOT_ONLY)


def _records(content: Any, keys: List[str]) -> List[Dict[str, Any]]:
    if not isinstance(content, dict):
        return []
    found: List[Dict[str, Any]] = []
    for key in keys:
        value = content.get(key)
        if isinstance(value, dict):
            found.append(value)
        elif isinstance(value, list):
            found.extend(item for item in value if isinstance(item, dict))
    return found


def tombstone_fields(manager: Any, ids: List[str]) -> Dict[str, Dict[str, Any]]:
    """``deleted_at`` / ``deleted_by_user_id`` of the deleted rows among
    ``ids``, in one query, as ROOT reads them (the caller is ROOT)."""
    db = getattr(manager, "DB", None)
    if not ids or db is None or not hasattr(db, "deleted_at"):
        return {}
    rows = db.list(
        requester_id=manager.requester.id,
        model_registry=manager.model_registry,
        return_type="db",
        filters=[db.id.in_(ids), db.deleted_at.isnot(None)],
        include_deleted=True,
    )
    return {
        str(row.id): {
            "deleted_at": row.deleted_at,
            "deleted_by_user_id": getattr(row, "deleted_by_user_id", None),
        }
        for row in rows
    }


def with_tombstone_fields(response: Any, manager: Any, keys: List[str]) -> Any:
    """Add ``deleted_at`` / ``deleted_by_user_id`` (null on a live row) to
    each record of a route's JSON answer."""
    if not isinstance(response, JSONResponse) or response.status_code >= 400:
        return response
    try:
        content = json.loads(bytes(response.body))
    except ValueError:
        return response
    records = _records(content, keys)
    if not records:
        return response
    ids = [str(record["id"]) for record in records if record.get("id")]
    deleted = tombstone_fields(manager, ids)
    for record in records:
        found = deleted.get(str(record.get("id")), {})
        for field in TOMBSTONE_FIELDS:
            record[field] = found.get(field)
    headers = {
        name: value
        for name, value in response.headers.items()
        if name.lower() not in ("content-length", "content-type")
    }
    return JSONResponse(
        content=jsonable_encoder(content),
        status_code=response.status_code,
        headers=headers,
    )


def accepts_include_deleted(
    get_manager: Callable[[Any, Any], Any],
    manager_property: Any,
    keys: List[str],
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Give a generated read endpoint the ``include_deleted`` query
    parameter. ``keys`` name where its JSON answer holds the records
    (the resource's singular or plural name)."""
    from zephyrex.database.AbstractDatabaseEntity import audit_reads

    def decorate(endpoint: Callable[..., Any]) -> Callable[..., Any]:
        @functools.wraps(endpoint)
        def wrapper(*args: Any, include_deleted: bool = False, **kwargs: Any) -> Any:
            if not include_deleted:
                return endpoint(*args, **kwargs)
            manager = get_manager(kwargs["manager"], manager_property)
            require_root(manager)
            with audit_reads():
                response = endpoint(*args, **kwargs)
                return with_tombstone_fields(response, manager, keys)

        signature = inspect.signature(endpoint)
        parameter = inspect.Parameter(
            INCLUDE_DELETED,
            inspect.Parameter.KEYWORD_ONLY,
            default=Query(False, description=_DESCRIPTION),
            annotation=bool,
        )
        wrapper.__signature__ = signature.replace(  # type: ignore[attr-defined]
            parameters=[*signature.parameters.values(), parameter]
        )
        return wrapper

    return decorate
