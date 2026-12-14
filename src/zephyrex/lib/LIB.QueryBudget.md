# QueryBudget: catch a call that reads more than it uses

`lib.QueryBudget` records the database work of one call and reports it when
the call breaks its budget. The framework opens one scope per HTTP request
(`QueryBudgetMiddleware`) and one per agent ability call (`AbilityInvoker`),
so every app built on it is covered without code of its own.

## Why

The list scalability tests (`LIB.Scalability.md`) measure a manager's own
`list()` as its table grows. They cannot see an app route or ability that
calls `list()` badly. In rpg-ai (2026-12-10) a dice roll:

1. listed a game system's whole traits table and filtered it in Python,
   once per `@stat`;
2. looked up person traits with one `list()` per trait inside a loop;
3. listed every item instance with no filter, then filtered by location.

Each call ran few queries, and the host was idle. What grew was rows read:
`traits` saw 50,863 scans of the whole table, `person_traits` 71,321.

## What a scope records

| Record | Source | Breach |
|---|---|---|
| Each SELECT, by shape (whitespace collapsed, IN-lists reduced to `IN (…)`) | `before_cursor_execute` on every engine | one shape run more than `QUERY_BUDGET_MAX_REPEATS` times (default 25): an N+1 |
| Rows each framework read returned, per table | `DB.list` | more than `QUERY_BUDGET_MAX_ROWS` in the call (default 5000) |
| Each manager `list()` with no filter, no keyword criteria and no limit or page | `AbstractLogicManager.list` | any, unless `QUERY_BUDGET_UNFILTERED=false` |

Writes are counted but are never an N+1: a batch insert runs one statement
per row by design.

## What a breach does

`QUERY_BUDGET_MODE`:

- `raise`: `QueryBudgetExceeded` (an `AssertionError`) at the end of the
  call. For an app's test suite.
- `log`: one warning naming the call (`GET /v1/roll`,
  `ability rpg.roll_dice`) and each breach. The default outside production.
- `off`: nothing is recorded. The default in production and staging.

## Using it directly

```python
from zephyrex.lib.QueryBudget import Budget, query_scope

with query_scope("nightly sync", Budget(max_repeats=10), mode="raise") as report:
    run_sync()
print(report.summary())
```

A scope inside another records on its own. Work that outlives the call (a
task or thread the request started) stops counting when the scope closes.

## Fixing a breach

- Whole table, filtered in Python: put the filter into `list()`
  (`filters=[Manager.DB.name == name]` or keyword criteria).
- Lookup per item: one `list(filters=[DB.id.in_(ids)])`, or
  `per_partition=` for each parent's children, then group in Python.
- No filter at all: say what you want, or page with `limit`.
