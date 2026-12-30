# `audit_retention` extension

Retention policy management, archival to object storage, and legal-hold
workflows. Formerly under `extensions/Retention*.py` + the admin endpoint
under `endpoints/EP_Retention_Admin.py` in the core.

## Why this is an extension

Retention is a compliance/operational concern, not a framework primitive.
Single-region, low-regulation deployments do not need jurisdictional
windows or legal holds. The extension makes it opt-in and keeps the core
free of regulatory assumptions.

## Admin routes

`EXT_AuditRetention.routers()` serves these only when
`AUDIT_RETENTION_SERVICE_ID` is set. Empty, the default, serves none of them.

| Route | Does |
|---|---|
| `GET /admin/retention/policy` | Each class: its window, whether it archives, whether it is held |
| `GET /admin/retention/legal-hold` | Each class that is or was held, with who, when and why |
| `POST /admin/retention/legal-hold` | Holds a registered class (404 for another, 409 when held) |
| `POST /admin/retention/legal-hold/release` | Releases its holds. ROOT itself only |
| `GET /admin/retention/legal-hold/release` | The classes released and not held again |
| `DELETE /admin/retention/legal-hold/release/{registration_name}` | Puts the last released hold back |

The abilities `retention_policy` and `legal_hold` (`status`, `place`,
`release`) do the same for server code. No agent can call either, whoever
granted it.

Its value is the id of the `ScheduledService` the deployment registers with
`make_retention_scheduled_service`; the routes look that service up on each
request and answer 503 until it is registered. They are the operator's:
401 to an anonymous caller, 403 to any signed-in user but ROOT or SYSTEM.

## Legal holds

While a class is held, no pass deletes any of its rows. Holds are rows of
`audit_retention_holds`, which every worker reads and only
`BLL_RetentionHolds` writes: no route, GraphQL type or manager reaches the
table. Rows are never deleted. A release fills a row's release columns once;
putting a hold back adds a row.

- **Declared in code** (`RetentionPolicy.legal_hold`): recorded as a row when
  the service starts, or at the next pass. From then on only a release lifts
  it: a deploy that drops the declaration does not. Released, it stays
  released while the code still gives the same reason; a new reason is a new
  hold.
- **On a user** (`privacy`, when loaded): a pass keeps the rows that name them
  in `user_id`, `created_by_user_id`, or `resource_id` where `resource_type`
  is `user`. A class with other columns names them in its registration's
  `user_columns`. While any user is held, a row with none of these columns is
  kept too.
- **Who**: ROOT and SYSTEM read, place and put back. Only ROOT itself
  releases: a request with the configured `ROOT_API_KEY`, or server code
  outside any request. An issued API key (even ROOT's own), any session, and
  code that names ROOT inside someone else's request are refused. The service
  checks this, so an `admin_check` of your own cannot loosen it.
- **Audit**: a release is emitted first, and refused (503) if that fails. If
  the release itself then fails, a `retention_legal_hold_release_failed` event
  with the same `event_id` follows. A
  hold that was placed stands even if its event fails.
- **When holds cannot be read**, a pass deletes nothing and reports why. The
  extension must therefore be loaded in the app whose service runs: it owns
  the table.
- **A hold placed during a pass**: the holds are read again right before each
  deletion. On PostgreSQL the deletion and the placing take one lock, so an
  accepted hold is never followed by a deletion. On SQLite there is no such
  lock, and a hold placed in the moment between that read and the deletion
  comes too late for that batch.

## Layout

```
extensions/audit_retention/
├── __init__.py
├── BLL_RetentionPolicy.py      # Policy entity + window parsing
├── BLL_RetentionHolds.py       # The legal holds' table and store
├── BLL_RetentionService.py     # Apply policy, place / release legal holds
├── MemoryHolds.py              # Holds in one process, for tests
├── BLL_RetentionArchive.py     # Archive callback over the deployment's object storage
├── EP_Retention_Admin.py       # Admin endpoints for policies and legal holds
├── EXT_AuditRetention.py       # Extension class
├── manifest.toml
└── migrations/versions/
```
