# `privacy` extension

PII classification metadata, log redaction helpers, right-to-erasure
orchestration, and GDPR/CCPA data export. Formerly `lib/PII.py` in the
core.

## Why this is an extension

Compliance/privacy is not a framework primitive. Deployments without PII
obligations don't carry classification metadata or erasure orchestration.
Extracting privacy keeps the core scaffold neutral on jurisdiction.

## Layout

```
extensions/privacy/
├── __init__.py
├── BLL_PII.py            # PIIClass enum, redact_field, erasure orchestrator
├── Erasure.py            # the erasers every account deletion runs
├── Retention.py          # the erasure settings and retention_for
├── BLL_Retention.py      # kept-back erasures, legal holds, their routes
├── Export.py             # the exporters every account's export runs
├── BLL_Export.py         # the export's route
├── Purge.py              # the daily purge, and the daily run of due erasures
├── migrations/versions/  # privacy_pending_erasures, privacy_legal_holds
├── EXT_Privacy.py
└── manifest.toml
```

## Erasure on account deletion

An account deleting itself (`DELETE /v1/user`) first runs the eraser each
loaded extension registered (`register_eraser`), in reverse registration
order. When they all succeed, its sign-in records go last: the erasers
registered with `signs_out=True` (auth_session's, which revokes and deletes
the account's sessions), then its credentials. A failed eraser keeps the
account, signed in, to try again.

## Export: a user's data

`GET /v1/privacy/export` returns everything held about the requester (the
right of access and portability): `{user_id, exported_at, sections}`, with
the account under `sections.account`, then a section per loaded extension
that registered an exporter (`register_exporter(name, fn)`, where
`fn(user_id, model_registry)` returns a model, models, or JSON values). ROOT
and SYSTEM may export any user (`?user_id=`); a user naming anyone else gets
403, and a deleted account 404.

Every extension that registers an eraser registers an exporter
(`Export.register_exporter`), beside it: what is erased on deletion is
exactly the user's personal data. `Exporters_test` fails when one is
missing, and the boot logs a warning for an app's own extension that has an
eraser and no exporter. An exporter returns the user's own live rows, read
as ROOT (`live_rows`): no tombstones, no other user's rows. The in-framework
ones: agreements, auth_session, calendar, genealogy, gifts, health, media,
payment, rota.

A plain link downloads it: a GET takes the `zx_session` cookie alone, with no
CSRF header (an Authorization header or API key works too). The answer is
`application/json` with `Content-Disposition: attachment;
filename="<app>-data-export-<YYYY-MM-DD>.json"` (`APP_NAME` reduced to
`[A-Za-z0-9._-]`) and `Cache-Control: no-store`.

- No secret leaves. A model is dumped without its write-only
  (`Field(exclude=True)`) fields, and a plain dict loses any key named like a
  write-only field of the app's models (`password_hash`, `token_hash`...).
- A legal hold changes nothing: it keeps data, it does not withhold it from
  its subject.
- An exporter that fails is logged; its section is
  `{"_error": "This section could not be exported. Try again later."}`, and
  the others are still exported.
- Built in the request, rate-limited to 5 an hour per user (429 past that).
  An exporter returns records, not file bodies: it lists files rather than
  inlining them.

## Retention: what erasure keeps back

Some laws require data to be kept after its owner deletes their account.
Two settings decide what erasure keeps, both checked when the app boots: an
eraser name nothing registered, a value that is not a whole number of days
(at least 1) or `forever`, a sign-in eraser, or a mode other than the two
below **fails the boot**, so a typo never erases what a law says to keep.

| Setting | Value | Meaning |
|---|---|---|
| `PRIVACY_ERASURE` | `immediate` (default) | Deleting an account runs every data eraser, less those retention keeps back. |
| | `off` | No data eraser runs: the account is soft-deleted and its data stays. The account is still signed out (its sessions and credentials always go). `PRIVACY_PURGE_DELETED_AFTER_DAYS` still governs what was deleted. |
| `PRIVACY_ERASURE_RETAIN` | `name=days` or `name=forever`, comma-separated | Each eraser, by the name it was registered under, keeps its data that long after the deletion. Unset, everything is erased at deletion, as before. |

A kept-back eraser is skipped at deletion and recorded in
`privacy_pending_erasures` (the user, the eraser and when it is due; none for
`forever`). The deletion itself is never held up. A daily service runs each
one once it is due and the account is still deleted; a failed one stays for
the next day. The erasure report's `retained` (`{eraser: due time or
"forever"}`), the log, and `retained_for(user_id, model_registry)` say what
was kept and until when (GDPR Art. 17(3): the user is told what a legal
obligation keeps).

Examples:

```bash
# GDPR, with payment records kept for the tax authorities (7 years):
PRIVACY_ERASURE_RETAIN="payment=2555"

# HIPAA: health records 6 years from the last entry.
PRIVACY_ERASURE_RETAIN="health=2190"

# SOX / financial: 7 years of payment records and signed agreements; the
# agreements themselves kept for good.
PRIVACY_ERASURE_RETAIN="payment=2555,agreements=forever"

# Erasure handled outside the framework: sign out only.
PRIVACY_ERASURE=off
```

An app whose users fall under different laws decides per user instead of
per deployment: `set_retention_for(fn)`, where `fn(eraser, user_id)` answers
`None` (erase now), a `timedelta` (keep that long) or `FOREVER`, e.g. from the
user's region. An answer that raises or makes no sense keeps the data for
good, with an error in the log.

## Legal holds

A legal hold keeps everything of one user: while it is in place nothing of
theirs is erased (at deletion, everything is recorded as pending instead)
and the daily due run skips them. Purge keeps their account, every row naming
them as its user or creator, and every row whose foreign keys lead to one of
those at any depth (a message from someone else in their deleted
conversation). Released, what fell due meanwhile is erased on the next daily
pass, and Purge takes their rows again.

Placing a hold and a purge pass take the same lock (a transaction-scoped
advisory lock on PostgreSQL, the single write lock on SQLite), and the pass
reads the holds inside its own transaction. A hold is therefore either seen
by a pass and kept, or accepted only once the running pass has committed:
a `200` for a hold never comes back while a pass is deleting that user's
rows. On SQLite a placement waits for the pass for at most the connection's
busy timeout, then fails (no hold, an error) rather than succeed early.

Holds are ROOT's alone (ability `privacy_legal_hold`), each with a reason:

| Route | |
|---|---|
| `POST /v1/privacy/legal-hold/{user_id}` `{"reason": ...}` | Place a hold (409 if one is in place). |
| `POST /v1/privacy/legal-hold/{user_id}/release` `{"reason": ...}` | Release it (404 if none). |
| `GET /v1/privacy/legal-hold/{user_id}` | Whether one is in place, and the latest hold. |

Each hold is its own record in `privacy_legal_holds` (who placed it and why,
who released it and why), never deleted. Placing and releasing also log a
warning and, when meta_logging is loaded, write the audit log. A release whose
audit record cannot be written is refused (503) and the hold stays.

## Purge

A delete is soft: the row is hidden but stays. Set
`PRIVACY_PURGE_DELETED_AFTER_DAYS` (a whole number of days) and a daily
service removes, for good, every row in every table deleted longer ago than
that. A deleted row that anything still points at stays (a live record filed
under it, a payment record naming its account, including through a foreign
key only the database declares), so no `ON DELETE CASCADE` ever takes a live
row with it. Unset, deletions stay soft for ever.
