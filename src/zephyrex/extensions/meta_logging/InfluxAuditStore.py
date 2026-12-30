# SPDX-License-Identifier: AGPL-3.0-or-later
"""The audit log in InfluxDB, for an app that has InfluxDB set up (SFO #181).

Every entry is first a row of ``audit_logs``, in the app's own database, so
an InfluxDB outage neither loses an entry nor refuses the action it records.
``ship_entries`` then writes waiting rows to InfluxDB and removes each once
InfluxDB has confirmed it: the table holds only what is not sent yet. An entry
InfluxDB refuses for what it holds stays there, logged as an error, and the
ones after it still go. A crash
between the two sends the same point again, which InfluxDB stores once.

Set up means: the app loaded the ``database`` extension, and its root
InfluxDB instance (or the environment it falls back to) names a 2.x server,
token, organisation and bucket. Otherwise the table is the audit log.

An entry is one point of the measurement ``audit_log``. ``action``,
``resource_type``, ``success`` and ``slot`` are tags. Ids are fields: an id
as a tag would make a series of every entry. Two points with the same tags
and time are one point to InfluxDB, so the entry's id also picks its ``slot``
and the nanoseconds its timestamp (in microseconds) leaves free.
"""

import json
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, Iterator, List, Optional, Sequence, Set, Tuple

from fastapi import HTTPException
from sqlalchemy import delete

from zephyrex.extensions.ExternalErrors import BaseExternalError
from zephyrex.lib.Logging import logger
from zephyrex.logic.RootAccess import db_for, live_row

MEASUREMENT = "audit_log"
BATCH_SIZE = 500
# Answers to a write that are about the points in it, not about the server,
# the token or the bucket.
_REFUSED_POINTS = frozenset({400, 413, 422})
# More refused entries than this is no longer about single entries.
MAX_REFUSED = 1000
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_TAGS = ("action", "resource_type", "success")
# Stored as fields of their own, to filter and sort by; "" stands for none.
_TEXT_FIELDS = ("id", "user_id", "resource_id", "created_by_user_id")
_TIME_FIELDS = ("timestamp", "created_at")
_FILTERABLE = frozenset((*_TAGS, *_TEXT_FIELDS, *_TIME_FIELDS, "privacy_impact"))
_TEXT_OPERATORS = {
    "eq": "r.{name} == {value}",
    "inc": "strings.containsStr(v: r.{name}, substr: {value})",
    "sw": "strings.hasPrefix(v: r.{name}, prefix: {value})",
    "ew": "strings.hasSuffix(v: r.{name}, suffix: {value})",
}


def _utc(value: datetime) -> datetime:
    return (
        value.replace(tzinfo=timezone.utc)
        if value.tzinfo is None
        else value.astimezone(timezone.utc)
    )


def _iso(value: datetime) -> str:
    """Fixed width, so that text order is time order."""
    return _utc(value).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _key(entry_id: str) -> Tuple[str, int]:
    """The slot and the spare nanoseconds ``entry_id`` picks."""
    import hashlib

    digest = hashlib.sha256(entry_id.encode()).digest()
    return f"{digest[0]:02x}", int.from_bytes(digest[1:5], "big") % 1000


def _nanoseconds(timestamp: datetime, entry_id: str) -> int:
    microseconds = (_utc(timestamp) - _EPOCH) // timedelta(microseconds=1)
    return microseconds * 1000 + _key(entry_id)[1]


def _rfc3339(nanoseconds: int) -> str:
    seconds, rest = divmod(nanoseconds, 10**9)
    at = _EPOCH + timedelta(seconds=seconds)
    return f"{at:%Y-%m-%dT%H:%M:%S}.{rest:09d}Z"


def flux_text(value: Any) -> str:
    """``value`` as a Flux string literal, whatever it holds: a quote would
    end the literal, and ``${`` would start an expression inside it."""
    escaped = str(value).replace("\\", "\\\\").replace('"', '\\"')
    escaped = escaped.replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t")
    return '"' + escaped.replace("${", "\\${") + '"'


def _refused(name: str, why: str) -> HTTPException:
    return HTTPException(
        status_code=422,
        detail=f"The audit log in InfluxDB cannot be read by {name}: {why}",
    )


def _conditions(name: str, value: Any) -> List[str]:
    """The Flux conditions for one criterion, as the database's list and
    search take them. One InfluxDB cannot apply is refused, never skipped:
    skipping would answer entries nobody asked for."""
    if name not in _FILTERABLE:
        raise _refused(name, "it is not a filter there")
    operators = value if isinstance(value, dict) else {"eq": value}
    conditions = []
    for operator, operand in operators.items():
        if operand is None and isinstance(value, dict):
            continue
        if name in _TIME_FIELDS:
            conditions.extend(_time_conditions(name, operator, operand))
        elif name in ("success", "privacy_impact"):
            if operator != "eq" or not isinstance(operand, bool):
                raise _refused(name, "it is true or false")
            conditions.append(f"r.{name} == {flux_text(str(operand).lower())}")
        elif operator in _TEXT_OPERATORS:
            text = flux_text("" if operand is None else operand)
            conditions.append(_TEXT_OPERATORS[operator].format(name=name, value=text))
        else:
            raise _refused(name, f"no operator {operator!r}")
    return conditions


def _time_conditions(name: str, operator: str, operand: Any) -> List[str]:
    try:
        if operator == "on":
            day = operand if isinstance(operand, date) else date.fromisoformat(operand)
            start = datetime(day.year, day.month, day.day, tzinfo=timezone.utc)
            return [
                f"r.{name} >= {flux_text(_iso(start))}",
                f"r.{name} < {flux_text(_iso(start + timedelta(days=1)))}",
            ]
        moment = (
            operand
            if isinstance(operand, datetime)
            else datetime.fromisoformat(operand)
        )
    except (TypeError, ValueError):
        raise _refused(name, f"{operand!r} is not a time")
    sign = {"before": "<", "after": ">", "eq": "=="}.get(operator)
    if sign is None:
        raise _refused(name, f"no operator {operator!r}")
    return [f"r.{name} {sign} {flux_text(_iso(moment))}"]


@dataclass(frozen=True)
class InfluxAuditStore:
    """The audit log of one app, in the InfluxDB ``config`` names."""

    config: Dict[str, Any]

    @contextmanager
    def _client(self) -> Iterator[Any]:
        from zephyrex.extensions.database.PRV_InfluxDB import PRV_InfluxDB

        client = PRV_InfluxDB._get_connection(self.config)
        try:
            yield client
        finally:
            client.close()

    def write(self, entries: Sequence[Any]) -> None:
        """Store ``entries``. Returns once InfluxDB has confirmed all of
        them, and raises otherwise."""
        from influxdb_client import Point, WritePrecision
        from influxdb_client.client.write_api import SYNCHRONOUS

        points = []
        for entry in entries:
            point = Point(MEASUREMENT).tag("slot", _key(entry.id)[0])
            point.tag("action", entry.action).tag("resource_type", entry.resource_type)
            point.tag("success", str(entry.success).lower())
            for name in _TEXT_FIELDS:
                point.field(name, str(getattr(entry, name) or ""))
            for name in _TIME_FIELDS:
                point.field(name, _iso(getattr(entry, name) or entry.timestamp))
            point.field("privacy_impact", str(entry.privacy_impact).lower())
            point.field("entry", entry.model_dump_json())
            point.time(_nanoseconds(entry.timestamp, entry.id), WritePrecision.NS)
            points.append(point)
        with self._client() as client:
            client.write_api(write_options=SYNCHRONOUS).write(
                bucket=self.config["influxdb_bucket"],
                org=self.config["influxdb_org"],
                record=points,
                write_precision=WritePrecision.NS,
            )

    def _matching(self, criteria: Dict[str, Any]) -> str:
        conditions = [
            condition
            for name, value in criteria.items()
            for condition in _conditions(name, value)
        ]
        flux = (
            'import "strings"\n'
            f"from(bucket: {flux_text(self.config['influxdb_bucket'])})\n"
            "  |> range(start: 0, stop: 2200-01-01T00:00:00Z)\n"
            f"  |> filter(fn: (r) => r._measurement == {flux_text(MEASUREMENT)})\n"
            '  |> pivot(rowKey: ["_time"], columnKey: ["_field"], '
            'valueColumn: "_value")\n'
            "  |> group()\n"
        )
        if conditions:
            flux += f"  |> filter(fn: (r) => {' and '.join(conditions)})\n"
        return flux

    def read(
        self,
        criteria: Dict[str, Any],
        *,
        sort_by: str = "created_at",
        descending: bool = False,
        limit: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """The entries matching ``criteria``, in order; at most ``limit``."""
        if sort_by not in _FILTERABLE:
            raise _refused(sort_by, "entries are not sorted by it there")
        flux = self._matching(criteria) + (
            f'  |> sort(columns: [{flux_text(sort_by)}, "id"], '
            f"desc: {str(descending).lower()})\n"
        )
        if limit is not None:
            flux += f"  |> limit(n: {int(limit)})\n"
        with self._client() as client:
            tables = client.query_api().query(flux, org=self.config["influxdb_org"])
            return [
                json.loads(record.values["entry"])
                for table in tables
                for record in table.records
            ]

    def remove(self, entries: Sequence[Dict[str, Any]]) -> None:
        """Remove ``entries`` (as ``read`` answers them): retention's purge.
        Each is named by its own time and slot, so nothing else goes."""
        with self._client() as client:
            deletes = client.delete_api()
            for entry in entries:
                at = _nanoseconds(
                    datetime.fromisoformat(entry["timestamp"]), entry["id"]
                )
                predicate = " AND ".join(
                    f"{name}={flux_text(value)}"
                    for name, value in (
                        ("_measurement", MEASUREMENT),
                        ("slot", _key(entry["id"])[0]),
                        ("action", entry["action"]),
                        ("resource_type", entry["resource_type"]),
                        ("success", str(entry["success"]).lower()),
                    )
                )
                deletes.delete(
                    _rfc3339(at),
                    _rfc3339(at + 1),
                    predicate,
                    bucket=self.config["influxdb_bucket"],
                    org=self.config["influxdb_org"],
                )


def audit_store(model_registry: Any) -> Optional[InfluxAuditStore]:
    """The app's InfluxDB audit store, or None when it has none set up."""
    if "database" not in model_registry.loaded_extension_names():
        return None
    from zephyrex.extensions.database.PRV_InfluxDB import (
        INFLUXDB_V2_REQUIRED,
        PRV_InfluxDB,
    )
    from zephyrex.logic.BLL_Providers import (
        ROOT_INSTANCE_SCOPE,
        ProviderInstanceModel,
        root_instance_name,
    )

    root = live_row(
        ProviderInstanceModel,
        model_registry,
        where=lambda db: [
            db.name == root_instance_name(PRV_InfluxDB.name),
            db.scope == ROOT_INSTANCE_SCOPE,
        ],
    )
    config = PRV_InfluxDB.connection_config(root)
    if config["influxdb_version"] != "2":
        return None
    if not all(config.get(name) for name in INFLUXDB_V2_REQUIRED):
        return None
    return InfluxAuditStore(config)


def _remove_rows(model_registry: Any, ids: Sequence[str]) -> int:
    """Remove ``audit_logs`` rows outright. A soft delete would keep every
    entry in the table this store exists to empty."""
    from zephyrex.extensions.meta_logging.BLL_Meta_Logging import AuditLogModel

    db = db_for(AuditLogModel, model_registry)
    with model_registry.DB.manager._get_db_session() as session:
        result = session.execute(delete(db).where(db.id.in_(list(ids))))
        return int(result.rowcount)


def _write_each(
    store: InfluxAuditStore, entries: Sequence[Any], refused: Set[str]
) -> List[str]:
    """Write ``entries``; the ids of those InfluxDB took. A batch refused for
    what is in it is halved until the entries at fault stand alone: their ids
    go to ``refused``. Any other failure is raised."""
    from influxdb_client.rest import ApiException

    try:
        store.write(entries)
        return [entry.id for entry in entries]
    except ApiException as error:
        if error.status not in _REFUSED_POINTS:
            raise
        if len(entries) == 1:
            refused.add(entries[0].id)
            logger.error(
                "meta_logging: InfluxDB refuses audit entry %s (%s %s); it stays "
                "in audit_logs",
                entries[0].id,
                error.status,
                error.reason,
            )
            return []
    middle = len(entries) // 2
    return [
        *_write_each(store, entries[:middle], refused),
        *_write_each(store, entries[middle:], refused),
    ]


def ship_entries(model_registry: Any, refused: Optional[Set[str]] = None) -> int:
    """Send waiting entries, oldest first, until none is left; how many went.
    Raises when InfluxDB does not confirm a batch, which then stays. Entries
    in ``refused`` are passed over, and those InfluxDB refuses are added."""
    store = audit_store(model_registry)
    if store is None:
        return 0
    refused = set() if refused is None else refused
    from zephyrex.extensions.meta_logging.BLL_Meta_Logging import AuditLogModel
    from zephyrex.logic.RootAccess import root_id

    db = db_for(AuditLogModel, model_registry)
    sent = 0
    while True:
        if len(refused) > MAX_REFUSED:
            raise RuntimeError(f"InfluxDB refuses over {MAX_REFUSED} audit entries")
        entries = db.list(
            requester_id=root_id(),
            model_registry=model_registry,
            return_type="dto",
            override_dto=AuditLogModel,
            filters=[db.id.not_in(refused)] if refused else [],
            order_by=[db.created_at.asc(), db.id.asc()],
            limit=BATCH_SIZE,
        )
        if not entries:
            return sent
        taken = _write_each(store, entries, refused)
        _remove_rows(model_registry, taken)
        sent += len(taken)


def purge_entries(model_registry: Any, entries: Sequence[Dict[str, Any]]) -> int:
    """Remove ``entries`` from wherever they are: retention's ``delete``."""
    if not entries:
        return 0
    waiting = _remove_rows(model_registry, [str(entry["id"]) for entry in entries])
    store = audit_store(model_registry)
    if store is None:
        return waiting
    store.remove(entries)
    return len(entries)


def unavailable(error: BaseExternalError) -> HTTPException:
    """The answer to a read while InfluxDB is away: part of the log would
    read as the whole of it."""
    logger.warning("meta_logging: the audit log cannot be read: %s", error)
    return HTTPException(
        status_code=503, detail="The audit log's InfluxDB is not answering"
    )
