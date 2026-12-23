# `billing` extension

Cost model registry, daily cost summaries, per-tenant cost audit
emission. Formerly `extensions/CostModel.py`, `CostSummary.py`,
`CostSummaryService.py`, `CostAuditEmitter.py` directly under the
extensions root.

## Why this is an extension

Cost tracking is a business-domain concern (chargeback, billing,
finance reconstruction). A generic framework should not assume that
every deployment is monetized. Deployments without billing don't
register cost models, and the framework's rotation hot path skips
the cost-emission codepath gracefully.

## Optional dependents

- `quota` lists this as an optional dependency. USD-denominated caps
  (`TenantCostCap`) require billing's cost model. Plain
  call/token/byte/message/row caps don't.

## Layout

```
extensions/billing/
├── __init__.py
├── BLL_CostModel.py             # CostModel ABC, ConstantCostModel, TenantCostCap
├── BLL_CostSummary.py           # CostSummaryModel, its read-only manager
├── BLL_CostSummaryService.py    # Daily/period roll-ups
├── BLL_CostAuditEmitter.py      # Emit per-call cost into the audit log
├── EXT_Billing.py
├── manifest.toml
└── migrations/versions/
```

## Rolling up

Each worker counts its own calls' cost in process, so the roll-up service
runs in every worker, and each worker rolls up its own counter into the same
summary rows (one per tenant, provider and ability in the period). With the
default writer, the passes take turns across the server's workers
(`held_across_workers`), and each pass reads the bucket's rows afresh, so no
worker writes back a total that another worker has since added to, and two
never both create a row. A pass runs on a worker thread, not the event loop.

## Reading cost summaries

`CostSummaryManager` serves the roll-ups read-only, over REST
(`GET /v1/cost_summary`, `GET /v1/cost_summary/{id}`,
`POST /v1/cost_summary/search`) and GraphQL. The roll-up service is their
only writer: the API has no create, update or delete, and the manager
refuses one (405) even from ROOT.

| Requester | Reads |
|---|---|
| ROOT, SYSTEM | every tenant's summaries |
| a team admin (the admin role or one extending it) | that team's, and their own account's |
| anyone else | their own account's only (a tenant is a team, or the user who made calls outside one) |

A summary outside the requester's scope is absent from lists, searches and
counts, and 404 by id. A filter narrows within the scope, never past it:
`?tenant_id=`, `?period_key=`, or the same fields in a search. `period` is a
`Literal`, which the list route filters in the operator form only and the
generic search filters skip, so the manager filters it itself:
`?period__eq=month`, `?period__neq=day`, `?period__in=day,week`, or
`{"period": {"eq": "month"}}` in a search. A text operator on it
(`inc`, `sw`, `ew`) is refused with 422 rather than ignored. Rows are read
as ROOT inside that scope, not through the generic permission filter: the
roll-up writes as SYSTEM, and every user may read SYSTEM's rows. A deleted
summary is never listed.

A team admin reads only the teams they hold the admin role in directly,
not those teams' sub-teams: the same scope as `TeamAuthority`, which
decides who manages a team.
