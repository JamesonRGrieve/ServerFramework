# SPDX-License-Identifier: AGPL-3.0-or-later
"""Audit and system log records, and the guards on the managers that read them.

``AuditLogModel`` and ``SystemLogModel`` are ordinary database models (the
``audit_logs`` and ``system_logs`` tables); their managers expose the standard
CRUD surface. Every call on either manager requires an authenticated requester
and is logged with its duration, and list/search calls are rate limited per
requester. The hooks are bound to these two manager classes only, so they act
solely in apps that loaded meta_logging.

Model fields are spelled ``Optional[...]``: the SQLAlchemy column builder
unwraps ``typing.Union`` only, so ``X | None`` would turn a JSON column into a
string one.
"""

import time
from collections.abc import Sized
from datetime import datetime, timezone
from typing import Any, ClassVar, Dict, List, Optional, Self

from fastapi import HTTPException
from pydantic import Field, model_validator

from zephyrex.extensions.ExternalErrors import BaseExternalError
from zephyrex.extensions.meta_logging.InfluxAuditStore import (
    audit_store,
    unavailable,
)
from zephyrex.pydantic2.sqlalchemy.indexes import TableIndex
from zephyrex.lib.InboundSecurity import within_limit
from zephyrex.logic.AbstractLogicManager.ownership import server_side
from zephyrex.lib.Logging import logger
from zephyrex.logic.AbstractLogicManager import (
    AbstractBLLManager,
    ApplicationModel,
    DateSearchModel,
    HookContext,
    HookTiming,
    ModelMeta,
    StringSearchModel,
    UpdateMixinModel,
    hook_bll,
)
from zephyrex.pydantic2.registry import BaseModel


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class _LogEntryCreate(BaseModel):
    """Create body shared by both log tables.

    ``timestamp`` (when the event occurred) defaults to now and is always
    written: the column is NOT NULL with no database default, and the manager
    persists only the fields a Create body marks as set."""

    timestamp: datetime = Field(
        default_factory=_utc_now, description="When the event occurred"
    )

    @model_validator(mode="after")
    def _always_persist_timestamp(self) -> Self:
        self.model_fields_set.add("timestamp")
        return self


class AuditLogModel(ApplicationModel, UpdateMixinModel, metaclass=ModelMeta):
    """One audited action: who did what to which resource, and whether it
    succeeded."""

    timestamp: datetime = Field(
        default_factory=_utc_now, description="When the event occurred"
    )
    user_id: Optional[str] = Field(
        None, description="ID of the user performing the action"
    )
    action: str = Field(..., description="Action being performed")
    resource_type: str = Field(..., description="Type of resource being accessed")
    resource_id: Optional[str] = Field(None, description="ID of the specific resource")
    ip_address: Optional[str] = Field(None, description="IP address of the request")
    user_agent: Optional[str] = Field(None, description="User agent string")
    success: bool = Field(True, description="Whether the action was successful")
    error_message: Optional[str] = Field(
        None, description="Error message if action failed"
    )
    additional_data: Optional[Dict[str, Any]] = Field(
        None, description="Additional context data"
    )
    privacy_impact: bool = Field(
        False, description="Whether this action has privacy implications"
    )
    data_categories: Optional[List[str]] = Field(
        None, description="Categories of data accessed"
    )

    table_comment: ClassVar[str] = (
        "Audit log entries for security and compliance tracking"
    )
    # The list reads this table serves, matched to their filter (SF Data,
    # created_at index plan); its migration builds them CONCURRENTLY.
    table_indexes: ClassVar[tuple[TableIndex, ...]] = (
        TableIndex(
            name="ix_audit_logs_created_live",
            columns=("created_at", "id"),
            where="deleted_at IS NULL",
        ),
    )

    class Create(_LogEntryCreate):
        user_id: Optional[str] = None
        action: str = Field(..., description="Action being performed")
        resource_type: str = Field(..., description="Type of resource being accessed")
        resource_id: Optional[str] = None
        ip_address: Optional[str] = None
        user_agent: Optional[str] = None
        success: bool = True
        error_message: Optional[str] = None
        additional_data: Optional[Dict[str, Any]] = None
        privacy_impact: bool = False
        data_categories: Optional[List[str]] = None

    class Update(BaseModel):
        success: Optional[bool] = None
        error_message: Optional[str] = None
        additional_data: Optional[Dict[str, Any]] = None
        privacy_impact: Optional[bool] = None
        data_categories: Optional[List[str]] = None

    class Search(ApplicationModel.Search, UpdateMixinModel.Search):
        timestamp: Optional[DateSearchModel] = None
        user_id: Optional[StringSearchModel] = None
        action: Optional[StringSearchModel] = None
        resource_type: Optional[StringSearchModel] = None
        resource_id: Optional[StringSearchModel] = None
        success: Optional[bool] = None
        privacy_impact: Optional[bool] = None


class SystemLogModel(ApplicationModel, UpdateMixinModel, metaclass=ModelMeta):
    """One system event from a named component."""

    timestamp: datetime = Field(
        default_factory=_utc_now, description="When the event occurred"
    )
    level: str = Field(
        ..., description="Log level (DEBUG, INFO, WARNING, ERROR, CRITICAL)"
    )
    component: str = Field(..., description="System component generating the log")
    message: str = Field(..., description="Log message")
    user_id: Optional[str] = Field(None, description="Associated user ID if applicable")
    request_id: Optional[str] = Field(None, description="Request ID for tracing")
    additional_data: Optional[Dict[str, Any]] = Field(
        None, description="Additional context data"
    )

    table_comment: ClassVar[str] = "General system logs for debugging and monitoring"
    # The list reads this table serves, matched to their filter (SF Data,
    # created_at index plan); its migration builds them CONCURRENTLY.
    table_indexes: ClassVar[tuple[TableIndex, ...]] = (
        TableIndex(
            name="ix_system_logs_created_live",
            columns=("created_at", "id"),
            where="deleted_at IS NULL",
        ),
    )

    class Create(_LogEntryCreate):
        level: str = Field(..., description="Log level")
        component: str = Field(..., description="System component")
        message: str = Field(..., description="Log message")
        user_id: Optional[str] = None
        request_id: Optional[str] = None
        additional_data: Optional[Dict[str, Any]] = None

    class Update(BaseModel):
        level: Optional[str] = None
        component: Optional[str] = None
        message: Optional[str] = None
        additional_data: Optional[Dict[str, Any]] = None

    class Search(ApplicationModel.Search, UpdateMixinModel.Search):
        timestamp: Optional[DateSearchModel] = None
        level: Optional[StringSearchModel] = None
        component: Optional[StringSearchModel] = None
        user_id: Optional[StringSearchModel] = None
        request_id: Optional[StringSearchModel] = None


# What ``list`` and ``search`` take besides criteria: the page, and what only
# the database can shape an answer by.
PAGING_OPTIONS = (
    "limit",
    "offset",
    "page",
    "page_size",
    "pageSize",
    "sort_by",
    "sort_order",
)
SHAPING_OPTIONS = ("include", "fields", "filters", "include_deleted", "per_partition")

AUDIT_APPEND_ONLY_DETAIL = "Audit log entries are append-only"


class AuditLogManager(AbstractBLLManager[AuditLogModel]):
    """Audit entries are written once and never changed or removed through
    the manager, whoever asks: an entry anyone could rewrite records
    nothing. Retention (``audit_retention``) purges expired rows through
    its own registered callable, not through this manager."""

    _model = AuditLogModel

    def _stored(
        self,
        criteria: Dict[str, Any],
        *,
        sort_by: Optional[str] = None,
        sort_order: Optional[str] = None,
        limit: Optional[int] = None,
    ) -> Optional[List[AuditLogModel]]:
        """The matching entries of an app whose audit log is in InfluxDB:
        those stored there and those still waiting to be sent, in order, at
        most ``limit``. None when the audit log is the table alone. Under the
        VIEW rule of the table: a person reads the entries they wrote, the
        server's own reads (ROOT, SYSTEM) all of them."""
        store = audit_store(self.model_registry)
        if store is None:
            return None
        given = {name: value for name, value in criteria.items() if value is not None}
        order = sort_by or "created_at"
        descending = (sort_order or "asc").lower() == "desc"
        # The waiting rows first: an entry sent between the two reads is then
        # in both, and counted once; the other way round it would be in
        # neither.
        waiting = (
            super().list(**given)
            if not any(isinstance(value, dict) for value in given.values())
            else super().search(**given)
        )
        if not server_side(self.requester.id):
            given["created_by_user_id"] = self.requester.id
        try:
            sent = store.read(given, sort_by=order, descending=descending, limit=limit)
        except BaseExternalError as error:
            raise unavailable(error) from error
        found = {entry.id: entry for entry in waiting}
        for entry in sent:
            found[entry["id"]] = AuditLogModel.model_validate(entry)

        def position(entry: AuditLogModel) -> Any:
            value = getattr(entry, order)
            if isinstance(value, datetime) and value.tzinfo is None:
                value = value.replace(tzinfo=timezone.utc)
            return ("" if value is None else value, entry.id)

        entries = sorted(found.values(), key=position, reverse=descending)
        return entries if limit is None else entries[:limit]

    def _paged(self, options: Dict[str, Any]) -> Optional[List[AuditLogModel]]:
        """``list``'s and ``search``'s answer from InfluxDB, or None."""
        criteria = dict(options)
        paging = {name: criteria.pop(name, None) for name in PAGING_OPTIONS}
        shaping = {name: criteria.pop(name, None) for name in SHAPING_OPTIONS}
        if audit_store(self.model_registry) is None:
            return None
        refused = sorted(name for name, value in shaping.items() if value)
        if refused:
            raise HTTPException(
                status_code=422,
                detail=f"The audit log in InfluxDB does not take: {refused}",
            )
        offset = paging["offset"] or 0
        limit = paging["limit"]
        size = paging["page_size"] or paging["pageSize"]
        page = paging["page"]
        if page is not None and size is not None:
            limit = size
            if page < 0:
                pages = max(1, -(-len(self._stored(criteria) or []) // size))
                page = max(0, pages + page) + 1
            offset = (page - 1) * size
        entries = self._stored(
            criteria,
            sort_by=paging["sort_by"],
            sort_order=paging["sort_order"],
            limit=None if limit is None else offset + limit,
        )
        return None if entries is None else entries[offset:]

    # The reads take their options by name only: which of them InfluxDB can
    # answer is told by their names (``_paged``).
    def get(self, **kwargs: Any) -> AuditLogModel:  # type: ignore[override]
        if kwargs.get("id") is not None:
            stored = self._paged(kwargs)
            if stored is not None:
                if not stored:
                    raise HTTPException(
                        status_code=404, detail="Audit log entry not found"
                    )
                return stored[0]
        entry: AuditLogModel = super().get(**kwargs)
        return entry

    def list(self, **kwargs: Any) -> List[AuditLogModel]:  # type: ignore[override]
        stored = self._paged(kwargs)
        return super().list(**kwargs) if stored is None else stored

    def search(self, **kwargs: Any) -> List[AuditLogModel]:  # type: ignore[override]
        stored = self._paged(kwargs)
        return super().search(**kwargs) if stored is None else stored

    def count(self, **kwargs: Any) -> int:
        stored = self._stored(kwargs)
        return super().count(**kwargs) if stored is None else len(stored)

    def log_audit_event(self, event: AuditLogModel.Create) -> AuditLogModel:
        """Persist one audit event (the entry point for audit producers such
        as billing's cost-audit emitter)."""
        logged: AuditLogModel = self.create(**event.model_dump())
        return logged

    def update(self, id: str, **kwargs: Any) -> AuditLogModel:
        raise HTTPException(status_code=405, detail=AUDIT_APPEND_ONLY_DETAIL)

    def batch_update(self, items: List[Dict[str, Any]]) -> List[Any]:
        raise HTTPException(status_code=405, detail=AUDIT_APPEND_ONLY_DETAIL)

    def delete(self, id: str) -> None:
        raise HTTPException(status_code=405, detail=AUDIT_APPEND_ONLY_DETAIL)

    def batch_delete(self, ids: List[str]) -> None:
        raise HTTPException(status_code=405, detail=AUDIT_APPEND_ONLY_DETAIL)


class SystemLogManager(AbstractBLLManager[SystemLogModel]):
    _model = SystemLogModel


META_LOG_QUERY_LIMIT = 20
META_LOG_QUERY_WINDOW_SECONDS = 60
RATE_LIMITED_QUERY_METHODS = frozenset({"list", "search"})
_ACCESS_STARTED_AT = "meta_logging_access_started_at"


def require_requester_hook(context: HookContext) -> None:
    """Reject any log operation from a manager built without a requester."""
    if context.manager.optional_requester is None:
        raise HTTPException(
            status_code=401, detail="Authentication required for log access"
        )


def access_log_hook(context: HookContext) -> None:
    """Record who touched the logs, how long it took and how much came back."""
    requester_id = context.manager.requester.id
    if context.timing == HookTiming.BEFORE:
        context.condition_data[_ACCESS_STARTED_AT] = time.monotonic()
        logger.debug(
            "Meta logging access: %s by user %s", context.method_name, requester_id
        )
        return
    duration = time.monotonic() - context.condition_data[_ACCESS_STARTED_AT]
    result_count = len(context.result) if isinstance(context.result, Sized) else 0
    logger.debug(
        "Meta logging completed: %s by user %s, success=%s, duration=%.3fs, "
        "results=%d",
        context.method_name,
        requester_id,
        context.result is not None,
        duration,
        result_count,
    )


def query_rate_limit_hook(context: HookContext) -> None:
    """Limit each requester to META_LOG_QUERY_LIMIT log queries per window,
    counted through the framework's shared rate-limit counter (process-wide,
    or distributed when one is wired) so the tally outlives the per-request
    manager. The server's own reads (ROOT, SYSTEM) are not counted: a budget
    meant for people would otherwise starve retention and exports. A counter
    that is down refuses the query rather than letting log reads run
    unmetered."""
    if context.method_name not in RATE_LIMITED_QUERY_METHODS:
        return
    requester = context.manager.optional_requester
    if requester is None or server_side(requester.id):
        return
    if within_limit(
        f"meta_logging_query:{requester.id}",
        META_LOG_QUERY_LIMIT,
        META_LOG_QUERY_WINDOW_SECONDS,
        fail_closed=True,
    ):
        return
    logger.warning("Meta logging query rate limit exceeded by user %s", requester.id)
    raise HTTPException(
        status_code=429,
        detail="Too many log queries. Please wait before trying again.",
    )


def _bind_log_manager_hooks(manager_class: type[AbstractBLLManager[Any]]) -> None:
    hook_bll(manager_class, timing=HookTiming.BEFORE, priority=1)(
        require_requester_hook
    )
    hook_bll(manager_class, timing=HookTiming.BEFORE, priority=5)(access_log_hook)
    hook_bll(manager_class, timing=HookTiming.BEFORE, priority=10)(
        query_rate_limit_hook
    )
    hook_bll(manager_class, timing=HookTiming.AFTER, priority=95)(access_log_hook)


# Bound once, at import, to meta_logging's own manager classes: the hooks fire
# only where those managers run, i.e. in apps that loaded this extension.
_bind_log_manager_hooks(AuditLogManager)
_bind_log_manager_hooks(SystemLogManager)
