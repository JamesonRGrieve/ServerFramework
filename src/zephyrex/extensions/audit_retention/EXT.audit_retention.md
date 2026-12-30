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
| `GET /admin/retention/archive` | The newest 200 archived files (`?class_name=`) |
| `POST /admin/retention/archive/{archive_id}/verify` | Whether a file is still what was stored |
| `POST /admin/retention/archive/{archive_id}/restore` | Puts its rows back, for a `reason`. ROOT itself only |
| `POST /admin/retention/archive/{archive_id}/delete` | Deletes the file for good, for a `reason`. ROOT itself only |
| `GET /admin/retention/legal-hold` | Each class that is or was held, with who, when and why |
| `POST /admin/retention/legal-hold` | Holds a registered class (404 for another, 409 when held) |
| `POST /admin/retention/legal-hold/release` | Releases its holds. ROOT itself only |
| `GET /admin/retention/legal-hold/release` | The classes released and not held again |
| `DELETE /admin/retention/legal-hold/release/{registration_name}` | Puts the last released hold back |

The abilities `retention_policy`, `legal_hold` (`status`, `place`, `release`)
and `retention_archive` (`status`, `verify`, `restore`, `delete`) do the same for server code. No
agent can call any of them, whoever granted it.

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

## Archives

Rows of a class whose policy archives (`archive_to` is not `none`) are stored
in the operator's cloud store before they are deleted, and are deleted only
once their file was read back, matched its SHA-256 and was recorded. If any of
that fails, or anything below is missing, **nothing is archived and nothing is
deleted**; the pass report says why.

What a deployment sets up:

1. The `cloud` extension, loaded in the app whose retention service runs.
2. A cloud provider instance of root scope, with **its own bucket and
   credentials**, and the setting `reserved_for` = `audit_retention`. The mark
   keeps every cloud ability out of it, in every app on the database, whoever
   granted it. Should someone clear it, nothing more is archived there, and
   an app that loads `audit_retention` still keeps the cloud abilities out of
   a store that holds archives. It covers the instance and not the bucket: a second instance
   with the same bucket would still reach the files.
3. `AUDIT_RETENTION_ARCHIVE_INSTANCE_ID`: that instance's id.
4. `AUDIT_RETENTION_ARCHIVE_KEYS`: `id:key` pairs, comma-separated, each key 32
   random bytes in base64. The first encrypts; keep the older ones listed for
   as long as their archives are kept. **Losing a key loses its archives.** Back
   the keys up separately, never in or beside the archive.

- **Files** are gzipped JSON lines sealed with AES-256-GCM (a 12-byte nonce,
  then the ciphertext), bound to their path:
  `audit-retention/<class>/<time>-<random>.jsonl.gz.enc`. Rows over 32 MB of
  JSON are split over several files, and each file's rows are deleted before
  the next is stored.
- **Records** are rows of `audit_retention_archives`: store, path, SHA-256 of
  the stored bytes, key id, number of rows. No route or GraphQL type reaches
  the table. Someone who can change both the store and the database can still
  forge one: turn on object lock in the bucket.
- **Lifecycle rule:** no pass deletes archives, so set a rule in the bucket for
  as long as the class must be kept. Until a file is gone, someone whose
  account was erased is still named in it: the rule bounds how long.
- **Restoring** (ROOT itself) hands a file's rows to the `restore` callback of
  its class's registration, once the file matched its record. The callback
  writes rows as they were, timestamps included, with no hook, notification
  or webhook, and leaves out a row whose id is there. 409 when the class has
  no such callback, is not registered, or is not under a legal hold: without
  one the next pass would archive and delete the rows again.
  - **Who was erased stays erased:** a row that names an account that is gone
    is dropped, unless that user is under a legal hold. So is a row with no
    user column, unless the registration says `names_users=False`: no row of
    that class is about a user. The answer counts them (`dropped`).
  - The server cannot check what a callback does: have each app's first one
    reviewed for security.
  - People named only in free text or nested data are not looked for.
- **Deleting** (ROOT itself) removes one file; its record stays, with who, when
  and why. 409 while its class is held, or while it has rows of a held user or
  rows that don't say whose they are and any user is held. 503 when it cannot
  be read, since nothing then says whose rows it has.
  - `deletion_started_at` on a listed archive: the store never confirmed. Try
    again. If the file is in fact gone it cannot be read, and the record stays
    as it is: a missing file looks the same as a store set up wrong.
  - In a bucket with versions the old version stays until a rule expires old
    versions. Object lock keeps the file until it lapses.
  - Run production on PostgreSQL: on SQLite a hold placed between the check
    and the deletion comes too late.
- **Audit** of both: the event goes out first (503 and nothing done when it
  fails), then one with the outcome and the same `event_id`.
- A hold placed while a file is being stored keeps its rows. After its release
  they are archived again: a second copy, both recorded.

## Layout

```
extensions/audit_retention/
├── __init__.py
├── BLL_RetentionPolicy.py      # Policy entity + window parsing
├── BLL_RetentionHolds.py       # The legal holds' table and store
├── BLL_RetentionService.py     # Apply policy, place / release legal holds
├── MemoryHolds.py              # Holds in one process, for tests
├── BLL_RetentionArchive.py     # Encrypted archives in the cloud store, and their table
├── MemoryArchives.py           # Archives in one process, for tests
├── EP_Retention_Admin.py       # Admin endpoints for policies and legal holds
├── EXT_AuditRetention.py       # Extension class
├── manifest.toml
└── migrations/versions/
```
