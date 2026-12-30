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
| Each statement run on the event loop's own thread, by calling site | `before_cursor_execute` | any, unless `QUERY_BUDGET_ON_LOOP=false` |
| Each manager `list()` with no filter, no keyword criteria and no limit or page | `AbstractLogicManager.list` | any, unless `QUERY_BUDGET_UNFILTERED=false` |

Writes are counted but are never an N+1: a batch insert runs one statement
per row by design.

A statement on the loop's thread comes from a synchronous manager call
inside an `async def` route or ability. While the database answers, every
request on that worker waits: rpg-ai dev (2026-12-14) logged 92 loop stalls,
405.9 s in all, from abilities reading through managers on the loop. The
report names the first frame outside the framework's database and manager
layers. Make the route or ability a plain `def` (the framework runs it off
the loop), or `await call_off_loop(manager.list, ...)`.

`collect_reports()` gathers every report closed while it is open, from any
thread: a test client serves requests on a thread of its own.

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
- On the loop: `def` instead of `async def`, or `call_off_loop`.

## Tests that hold every app to it

- **Query probes** (`zephyrex.testing.QueryProbes`, in `AbstractEPTest`):
  each custom route of the class under test has a probe in
  `query_probes = {"Manager.method": lambda ctx: ctx.server.get(...)}` or a
  reason in `query_probes_pending`. A route with neither fails. Each probe is
  called, then the extension's tables are copied six times
  (`zephyrex.testing.WorldCopy`: new ids, references remapped, same owners),
  and it is called again. Its statements and rows read must not grow by one
  per copy. The framework's routes start in
  `testing/query_probes_pending.json`, which only shrinks.
- **Ability probes** (`zephyrex.testing.AbilityProbes`): the same for each
  ability that takes a `requester_id`. A test calls
  `assert_abilities_flat({"extension.ability": lambda: ...}, engine, tables)`;
  one that lists all its user has is probed as a user with none. The
  framework's start in `testing/ability_probes_pending.json`, which only
  shrinks.
- **Query lint** (`zephyrex.testing.QueryLint`, in `AbstractEXTTest`): reads
  the extension's source for `list()` with no arguments, listed rows
  filtered in Python by an attribute, and `list()` once per loop item. A
  finding that is fine says why on its line, `# query-lint: <reason>`. The
  framework's own modules are held to `testing/query_lint_baseline.json`,
  which only goes down.
