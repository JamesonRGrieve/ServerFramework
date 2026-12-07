# SPDX-License-Identifier: AGPL-3.0-or-later
"""``GET /v1/<resource>/changes``: what changed, for a client's sync.

Over ``AbstractBLLManager.changes``: every record the requester may VIEW
created, updated or deleted at or after ``since``, oldest change first, a
page at a time (``after`` is the previous page's ``next``).

A live record is serialised as the LIST serialises it (its response model,
no write-only field, the field ACL); a deleted one is a tombstone carrying
``id`` and ``deleted_at`` only, never a field of what was deleted.

Fails closed: a manager that scopes its own ``list`` (CostSummary's tenants,
the user directory) would be bypassed by the generic VIEW read, so it gets
no feed unless it defines its own ``changes``.
"""

import inspect
from datetime import date, datetime
from typing import Any, Callable, Dict, List, Optional

from fastapi import HTTPException, Query, Request, status
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from zephyrex.lib.WriteOnly import write_only_fields

CHANGES_PATH = "/changes"
CHANGES_PARAMS = frozenset({"since", "after", "limit"})


def _own(method: Any) -> Any:
    """The method under any hook wrapper (``wrap_method_with_hooks`` keeps
    the raw one as ``__wrapped__``): a wrapped inherited ``list`` is still
    the generic one."""
    return inspect.unwrap(method) if callable(method) else method


def serves_changes(manager_class: Any) -> bool:
    """Whether the generic feed reads what this manager's LIST reads: its
    ``list`` is the generic one, or it answers ``changes`` itself."""
    from zephyrex.logic.AbstractLogicManager import AbstractBLLManager

    if manager_class is None or not hasattr(manager_class, "changes"):
        return False
    if _own(manager_class.changes) is not _own(AbstractBLLManager.changes):
        return True
    return _own(getattr(manager_class, "list", None)) is _own(AbstractBLLManager.list)


def _since(value: Optional[str]) -> Optional[datetime]:
    """``since`` as the filters read a moment: ISO 8601, any offset or Z,
    as naive UTC; a bare day is its midnight. Anything else is a 422."""
    from zephyrex.logic.AbstractLogicManager.manager import parse_datetime_filter

    if value is None:
        return None
    moment = parse_datetime_filter("since", value)
    if isinstance(moment, datetime):
        return moment
    if isinstance(moment, date):
        return datetime(moment.year, moment.month, moment.day)
    raise HTTPException(status_code=422, detail="since is not a date or time")


def _record_id(record: Any) -> str:
    if isinstance(record, dict):
        return str(record.get("id", ""))
    return str(getattr(record, "id", ""))


def serialize_live(
    records: List[Any],
    manager: Any,
    network_model: Any,
    target_model: Any,
    resource_name_plural: str,
) -> List[Dict[str, Any]]:
    """Live records as the LIST gives them: through the response model,
    without write-only fields, held to the field ACL."""
    from zephyrex.pydantic2.fastapi.resource import (
        apply_field_acl_to_payload,
        serialize_for_response,
    )

    serialized = serialize_for_response(records) or []
    try:
        envelope = network_model.ResponsePlural(**{resource_name_plural: serialized})
        serialized = (
            serialize_for_response(getattr(envelope, resource_name_plural)) or []
        )
    except ValidationError:
        pass
    hidden = write_only_fields(target_model)
    shown = [
        {key: value for key, value in item.items() if key not in hidden}
        for item in serialized
        if isinstance(item, dict)
    ]
    acl_shown: List[Dict[str, Any]] = apply_field_acl_to_payload(
        shown, manager, target_model
    )
    return acl_shown


def build_changes_route(
    router: Any,
    network_model: Any,
    target_model: Any,
    resource_name: str,
    resource_name_plural: str,
    manager_factory: Callable[..., Any],
    dependencies: Any,
    responses: Dict[Any, Any],
) -> None:
    """Register the feed on a top-level resource whose manager serves it."""
    from fastapi import Depends

    from zephyrex.logic.AbstractLogicManager.manager import (
        CHANGES_LIMIT_DEFAULT,
        CHANGES_LIMIT_MAX,
    )

    if not serves_changes(getattr(manager_factory, "__manager_class__", None)):
        return

    @router.get(
        CHANGES_PATH,
        summary=f"What changed among {resource_name_plural}, for a sync",
        description=(
            "Every record the requester may read that was created, updated or "
            "deleted at or after `since`, oldest first. A live record comes as "
            "`{changed_at, record}`, `record` as the list gives it; a deleted "
            "one as `{id, deleted_at}` only. Pass `next` back as `after` for "
            "the next page; it is null on the last."
        ),
        status_code=status.HTTP_200_OK,
        dependencies=dependencies,
        responses=responses,
        name=f"{resource_name}_changes",
    )
    def resource_changes(
        request: Request,
        since: Optional[str] = Query(
            None, description="ISO 8601 moment (any offset, or Z) or day"
        ),
        after: Optional[str] = Query(None, description="The previous page's next"),
        limit: int = Query(
            CHANGES_LIMIT_DEFAULT,
            description=f"Changes per page, 1 to {CHANGES_LIMIT_MAX}",
        ),
        manager: Any = Depends(manager_factory),
    ) -> JSONResponse:
        unknown = sorted(set(request.query_params) - CHANGES_PARAMS)
        if unknown:
            raise HTTPException(
                status_code=422,
                detail={
                    "error": f"Not a parameter of changes: {', '.join(unknown)}",
                    "invalid_fields": unknown,
                    "valid_fields": sorted(CHANGES_PARAMS),
                },
            )
        page = manager.changes(since=_since(since), after=after, limit=limit)
        live = [change for change in page.changes if change.deleted_at is None]
        shown = serialize_live(
            [change.record for change in live],
            manager,
            network_model,
            target_model,
            resource_name_plural,
        )
        if len(shown) != len(live):
            raise RuntimeError("changes: a live record did not serialise")
        entries: List[Dict[str, Any]] = []
        position = 0
        for change in page.changes:
            if change.deleted_at is not None:
                entries.append(
                    {"id": _record_id(change.record), "deleted_at": change.deleted_at}
                )
            else:
                entries.append(
                    {"changed_at": change.changed_at, "record": shown[position]}
                )
                position += 1
        return JSONResponse(
            content=jsonable_encoder({"changes": entries, "next": page.next}),
            status_code=status.HTTP_200_OK,
        )
