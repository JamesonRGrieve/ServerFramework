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

`EXT_AuditRetention.routers()` serves the legal-hold release routes
(`GET`/`POST /admin/retention/legal-hold/release`,
`DELETE /admin/retention/legal-hold/release/{registration_name}`) only when
`AUDIT_RETENTION_SERVICE_ID` is set. Empty, the default, serves none of them.
Its value is the id of the `ScheduledService` the deployment registers with
`make_retention_scheduled_service`; the routes look that service up on each
request and answer 503 until it is registered. They are the operator's:
401 to an anonymous caller, 403 to any signed-in user but ROOT or SYSTEM.

## Layout

```
extensions/audit_retention/
├── __init__.py
├── BLL_RetentionPolicy.py      # Policy entity + window parsing
├── BLL_RetentionService.py     # Apply policy, place / release legal holds
├── BLL_RetentionArchive.py     # Archive callback over the deployment's object storage
├── EP_Retention_Admin.py       # Admin endpoints for legal hold release
├── EXT_AuditRetention.py       # Extension class
├── manifest.toml
└── migrations/versions/
```
