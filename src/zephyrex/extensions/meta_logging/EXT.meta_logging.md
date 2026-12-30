# Meta Logging Extension

> **Extension Architecture**: For general extension patterns, see [EXT.Patterns.md](../EXT.Patterns.md).

`meta_logging` owns the framework's durable audit and system log records: two
database tables and the managers over them, and the hooks that fill the audit log. It
has no providers or endpoints. `database` is an optional dependency, for InfluxDB.

## Components

| File | Contents |
|------|----------|
| `EXT_Meta_Logging.py` | `EXT_Meta_Logging` — name, version, description only. |
| `BLL_Meta_Logging.py` | `AuditLogModel`, `SystemLogModel`, `AuditLogManager`, `SystemLogManager`, and the hooks bound to both managers. |
| `InfluxAuditStore.py`, `SVC_AuditShipping.py` | The audit log in InfluxDB, and the service that sends it there. |
| `BLL_Audit_Flows.py` | The hook and the observer that record changes and sign-ins. |
| `migrations/versions/` | `audit_logs` and `system_logs` tables (branch `ext_meta_logging`). |

## Models

**`AuditLogModel`** (`audit_logs`) — one audited action: `timestamp`,
`user_id`, `action`, `resource_type`, `resource_id`, `ip_address`,
`user_agent`, `success`, `error_message`, `additional_data` (JSON),
`privacy_impact`, `data_categories` (JSON list).

**`SystemLogModel`** (`system_logs`) — one system event: `timestamp`, `level`,
`component`, `message`, `user_id`, `request_id`, `additional_data` (JSON).

`timestamp` is when the event occurred. A Create body may supply it; otherwise
it is the time the body was built. It is always written (the column is
NOT NULL with no database default).

Model fields are spelled `Optional[...]` rather than `X | None`: the SQLAlchemy
column builder unwraps `typing.Union` only.

## Managers

Both managers carry the standard `AbstractBLLManager` CRUD surface; neither is
routed, so the logs are reached programmatically.

`AuditLogManager.log_audit_event(event: AuditLogModel.Create)` persists one
event and returns it. It is the entry point for audit producers — billing's
`make_cost_audit_emitter` writes each provider cost through it as an
`action="provider_cost"` row.

## Hooks

Bound at import of `BLL_Meta_Logging` to `AuditLogManager` and
`SystemLogManager` only, so they act solely where those managers run (apps that
loaded `meta_logging`) and are registered once per process.

| Hook | Timing | Behavior |
|------|--------|----------|
| `require_requester_hook` | before, priority 1 | 401 when the manager has no authenticated requester. |
| `access_log_hook` | before 5 / after 95 | Debug-logs the method, requester, success, duration and result count. |
| `query_rate_limit_hook` | before, priority 10 | `list`/`search` limited to `META_LOG_QUERY_LIMIT` (20) per requester per 60 s through the shared rate-limit counter; 429 beyond it. |

## What is recorded

| Source | `action` | Recorded |
|--------|----------|----------|
| Any manager, through one AFTER hook on `AbstractBLLManager` | `create`, `update`, `delete` | requester, record type and id, the names of the fields given |
| Sign-ins and new accounts (`register_auth_observer`) | `login`, `login_failed`, `register` | user (none when the identifier names nobody), IP address where the flow knows it |

A field's value is never recorded. An entry is written after the change is
committed; failing to write one is logged and undoes nothing. Not recorded:
reads, dry runs, and a change refused by an error. `AUDIT_LOG_CHANGES=false`
turns the first source off.

## The audit log in InfluxDB

An app that loads `database` and whose root InfluxDB instance (or the
`INFLUXDB_URL`, `INFLUXDB_TOKEN`, `INFLUXDB_ORG` and `INFLUXDB_BUCKET` it falls
back to) names a 2.x server keeps its audit log there (`InfluxAuditStore.py`).

- An entry is first a row of `audit_logs`. The `audit_shipping` service sends
  waiting rows every 5 seconds, in one worker of the server, and removes each
  once InfluxDB has confirmed it. While InfluxDB is away entries wait there: none
  is lost and no action is refused. An entry InfluxDB itself refuses (400, 413,
  422) stays in the table, is logged as an error and holds up no other; it is
  tried again when the server next starts.
- `AuditLogManager`'s `get`, `list`, `search` and `count` answer sent and waiting
  entries as one log, or 503 while InfluxDB is away. They filter and sort by
  `action`, `resource_type`, `resource_id`, `user_id`, `created_by_user_id`,
  `success`, `privacy_impact`, `timestamp`, `created_at` and `id`; anything else
  is a 422.
- `purge_entries` removes named entries, for a retention registration's `delete`.
- The bucket's own retention must be at least as long as the audit log's:
  InfluxDB drops what is older without asking.
- System logs stay in the database, and so does everything in an app with
  InfluxDB 1.x or none.

## Out of scope

Counting failed logins and locking accounts belong to `auth_lockout`
(`FailedLoginAttemptModel`) and `logic.BLL_Auth`; retention of audit data
belongs to `audit_retention`.

## Testing

`BLL_Meta_Logging_test.py` drives the hooks directly and, on a real app build
(private SQLite) that loaded `meta_logging`, persists and reads both log types,
runs billing's cost-audit emitter through `AuditLogManager`, and exercises the
bound hooks. `EXT_Meta_Logging_test.py` checks the extension's model set, that
the hooks are bound to the log managers only, and that an app without
`meta_logging` binds neither model.
