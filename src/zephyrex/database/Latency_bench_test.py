# SPDX-License-Identifier: AGPL-3.0-or-later
"""Database latency bench: a seeded SQLite app with about 10k
rows on its busy tables. For each busy route it records statements per
request, request and database time, and the EXPLAIN QUERY PLAN of every
distinct statement, flagging full scans and temp B-trees. It also measures
the permission filter alone for users in 0, 1 and 20 teams, sweeps page size
for N+1 shapes, and measures what-ifs: candidate indexes, a default ORDER BY,
ANALYZE, and pre-resolved team ids. Writes $SQLTRACE_DIR/$BENCH_TAG.json.

Not part of the suite: the suite collects it and skips it unless BENCH_SCALE
is set. Run it alone, on the build runner (about 18 minutes at 10000 rows,
so the session stall guard must allow it)::

    BENCH_SCALE=10000 ZEPHYREX_SESSION_STALL_TIMEOUT=10800 SQLTRACE_DIR=out \
        BENCH_TAG=latency pytest -n 0 -s src/zephyrex/database/Latency_bench_test.py

On PostgreSQL (the PostgresTestDatabases plugin on) the plans are
EXPLAIN text and BENCH_SECTIONS=jit runs every route's distinct reads under
EXPLAIN ANALYZE with JIT off, on at the server's thresholds, and forced.
The variants, whatif and analyze sections are SQLite-only.

BENCH_SECTIONS=profile (either database) runs BENCH_PROFILE_ROUTES (default
the two message lists) BENCH_PROFILE_REQUESTS times (20) with the endpoint
and its dependencies inline under cProfile, and records self time per
package (field ACL, JSON encoding, pydantic, SQLAlchemy, driver, the rest
of zephyrex) next to the database time, plus the top functions.

BENCH_SECTIONS=denials (either database) times every route and the filter
without the explicit noes' rule and with it, in turn, on the same rows: with no
denial, with BENCH_DENIALS of them (1000), a tenth naming the reader, and with
as many of which none names the reader.

BENCH_SCALE (required; 10000 measured sf-lat-*) sets the rows per busy table; BENCH_REPS
(default 5) the timed repetitions per measurement; BENCH_SECTIONS (default
all: chronos,sweep,order,whatif,variants,analyze) which sections run after
the routes and the filter, which always do; BENCH_COMBOS (default all)
which variant combinations those sections time, "none" for the baseline
alone (a before/after of a change to the filter itself).

The variants section prototypes rewrites of the permission filter as it
stood before 5eaa2b2d (which made two of them the code) by monkeypatching
StaticPermissions: the user's teams
resolved once and inlined, the live-team checks as EXISTS on the teams
primary key, and the grant EXISTS as uncorrelated IN; alone and combined,
each checked to admit exactly the ids the code does."""

import inspect
import json
import os
import random
import re
import statistics
import textwrap
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple, cast

import pytest
import sqlalchemy as sa
from sqlalchemy import event
from sqlalchemy.orm import aliased

from zephyrex.database import StaticPermissions as SP
from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.conversations.EXT_Conversations import EXT_Conversations
from zephyrex.testing.factories import create_user, current_if_match

OUT = os.environ.get("SQLTRACE_DIR", ".")
TAG = os.environ.get("BENCH_TAG", "latency")
REPS = int(os.environ.get("BENCH_REPS", "5"))
SCALE = int(os.environ.get("BENCH_SCALE") or "10000")

# Collected with the suite, run only when asked for.
pytestmark = pytest.mark.skipif(
    not os.environ.get("BENCH_SCALE"),
    reason=(
        "the latency bench runs only when asked for: set BENCH_SCALE (10000) "
        "and see this module's docstring for how to run it"
    ),
)
# Conversations the 1-team user owns: Chronos's heaviest owner-scoped list
# (tasks, up to ~2000 a user, walked 100 at a time by offset).
OWNED = int(os.environ.get("BENCH_OWNED", "2000"))
DENIALS = int(os.environ.get("BENCH_DENIALS", "1000"))
T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
rng = random.Random(1234)


def _log(*parts: Any) -> None:
    print(time.strftime("%H:%M:%S"), *parts, flush=True)


class _Trace:
    """Statements (with parameters and own time) run while ``on``."""

    def __init__(self) -> None:
        self.on = False
        self.rows: List[Dict[str, Any]] = []

    def before(self, conn, cursor, statement, params, context, executemany):
        if self.on:
            conn.info.setdefault("_bench_t", []).append(time.perf_counter())

    def after(self, conn, cursor, statement, params, context, executemany):
        if self.on and conn.info.get("_bench_t"):
            start = conn.info["_bench_t"].pop()
            self.rows.append(
                {
                    "sql": statement,
                    "params": params,
                    "ms": (time.perf_counter() - start) * 1000,
                    "many": executemany,
                }
            )

    @contextmanager
    def capture(self) -> Iterator[List[Dict[str, Any]]]:
        self.rows = []
        self.on = True
        try:
            yield self.rows
        finally:
            self.on = False


def _is_read(sql: str) -> bool:
    head = sql.lstrip().upper()
    if head.startswith("SELECT"):
        return True
    # A WITH that writes is not run under EXPLAIN ANALYZE.
    return head.startswith("WITH") and not re.search(
        r"\b(INSERT|UPDATE|DELETE)\b", head
    )


def _driver_params(params: Any) -> Any:
    if isinstance(params, dict):
        return params
    return tuple(params or ())


def _plan(engine: sa.Engine, sql: str, params: Any) -> List[str]:
    if not _is_read(sql):
        return []
    try:
        with engine.connect() as conn:
            if engine.dialect.name == "postgresql":
                rows = conn.exec_driver_sql(
                    "EXPLAIN " + sql, _driver_params(params)
                ).all()
                return [str(row[0]) for row in rows]
            rows = conn.exec_driver_sql(
                "EXPLAIN QUERY PLAN " + sql, _driver_params(params)
            ).all()
        return [str(row[-1]) for row in rows]
    except Exception as exc:  # a plan is best-effort
        return [f"EXPLAIN failed: {type(exc).__name__}: {exc}"[:300]]


# PostgreSQL JIT, measured per statement: off; on at the server's own
# thresholds (what a deployment gets); and forced (jit_above_cost 0), which
# shows what compiling would cost a statement the thresholds leave alone.
JIT_MODES: Dict[str, List[str]] = {
    "off": ["SET jit = off"],
    "on": ["SET jit = on"],
    "forced": ["SET jit = on", "SET jit_above_cost = 0"],
}


def _jit_profile(engine: sa.Engine, sql: str, params: Any) -> Dict[str, Any]:
    """EXPLAIN (ANALYZE, FORMAT JSON) of one read under each JIT mode: plan
    cost, planning and execution ms, and JIT's own timing when it ran
    (median of REPS runs)."""
    out: Dict[str, Any] = {}
    with engine.connect() as conn:
        try:
            for mode, settings in JIT_MODES.items():
                for setting in settings:
                    conn.exec_driver_sql(setting)
                runs = []
                for _ in range(REPS):
                    raw: Any = conn.exec_driver_sql(
                        "EXPLAIN (ANALYZE, FORMAT JSON) " + sql,
                        _driver_params(params),
                    ).scalar_one()
                    doc: Dict[str, Any] = (
                        json.loads(raw) if isinstance(raw, str) else raw
                    )[0]
                    jit = doc.get("JIT") or {}
                    timing = jit.get("Timing") or {}
                    total = timing.get("Total")
                    runs.append(
                        {
                            "cost": doc["Plan"]["Total Cost"],
                            "plan_ms": doc.get("Planning Time"),
                            "exec_ms": doc.get("Execution Time"),
                            "jit_functions": jit.get("Functions"),
                            "jit_ms": (total if not isinstance(total, dict) else None),
                        }
                    )
                conn.exec_driver_sql("RESET jit")
                conn.exec_driver_sql("RESET jit_above_cost")
                out[mode] = {
                    "cost": runs[0]["cost"],
                    "jit_functions": runs[0]["jit_functions"],
                    "plan_ms": round(statistics.median(r["plan_ms"] for r in runs), 3),
                    "exec_ms": round(statistics.median(r["exec_ms"] for r in runs), 3),
                    "jit_ms": (
                        round(statistics.median(r["jit_ms"] for r in runs), 3)
                        if all(r["jit_ms"] is not None for r in runs)
                        else None
                    ),
                }
        except Exception as exc:  # a profile is best-effort
            conn.rollback()
            out["error"] = f"{type(exc).__name__}: {exc}"[:300]
        finally:
            conn.exec_driver_sql("RESET ALL")
    return out


def _flags(plan: List[str]) -> List[str]:
    flags = []
    for line in plan:
        if line.lstrip().startswith("Seq Scan on"):
            flags.append("FULL " + line.strip())
        if re.match(r"^SCAN \S+$", line) or re.match(r"^SCAN \S+ AS \S+$", line):
            flags.append("FULL " + line)
        if "TEMP B-TREE" in line:
            flags.append(line)
    return flags


def _bench_indexes(engine: sa.Engine) -> List[str]:
    """The bench's own indexes still in the schema (none, between variants)."""
    with engine.connect() as conn:
        return [
            str(r[0])
            for r in conn.exec_driver_sql(
                "SELECT name FROM sqlite_master WHERE type = 'index'"
                " AND name LIKE 'bench%'"
            )
        ]


def _drop(engine: sa.Engine, name: str) -> None:
    with engine.begin() as conn:
        conn.exec_driver_sql(f'DROP INDEX IF EXISTS "{name}"')
    if name in _bench_indexes(engine):
        with engine.connect() as conn:
            conn.exec_driver_sql(f'DROP INDEX IF EXISTS "{name}"')
            conn.commit()
    if name in _bench_indexes(engine):
        _log("index still present after DROP:", name)


def _shape(sql: str) -> str:
    return re.sub(r"\s+", " ", sql)[:200]


SECTIONS = os.environ.get(
    "BENCH_SECTIONS", "chronos,sweep,order,whatif,variants,analyze"
).split(",")


# The variant combinations the variants and analyze sections time, by label
# ("grants_in", "live_exists+grants_in"); unset means all, "none" none.
_COMBOS = os.environ.get("BENCH_COMBOS")
COMBOS = None if _COMBOS is None else set(_COMBOS.split(",")) - {"none", ""}


def _want(section: str) -> bool:
    return section in SECTIONS


# The profile section's routes (labels from _routes) and its request count.
PROFILE_ROUTES = os.environ.get(
    "BENCH_PROFILE_ROUTES", "message.list(hot conv),message.list"
).split(",")
PROFILE_REQUESTS = int(os.environ.get("BENCH_PROFILE_REQUESTS", "20"))

# Self time is put in the first bucket whose marker is in the function's
# file or name; builtins (file "~") by their name, e.g. pydantic_core's.
_BUCKETS: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    ("field_acl", ("zephyrex/lib/FieldACL.py",)),
    ("json_encode", ("fastapi/encoders.py", "/json/", "_json.", "orjson")),
    ("pydantic", ("pydantic/", "pydantic_core")),
    ("sqlalchemy", ("sqlalchemy/",)),
    ("driver", ("psycopg", "asyncpg", "sqlite3")),
    ("zephyrex", ("zephyrex/",)),
    ("fastapi_starlette", ("fastapi/", "starlette/", "anyio/")),
)


def _bucket(filename: str, name: str) -> str:
    where = f"{filename} {name}" if filename == "~" else filename
    for bucket, markers in _BUCKETS:
        if any(m in where for m in markers):
            return bucket
    return "other"


def _func_label(key: Tuple[str, int, str]) -> str:
    filename, line, name = key
    if filename == "~":
        return name
    tail = filename.split("site-packages/")[-1].split("/src/")[-1]
    return f"{tail}:{line}:{name}"


@contextmanager
def _inline_threadpool(profiler: Any) -> Iterator[None]:
    """Run FastAPI's sync endpoints and dependencies inline, under
    ``profiler``: cProfile sees only the thread that enabled it, and the
    test client would otherwise run them on anyio's worker threads."""
    import fastapi.dependencies.utils as dependency_utils
    import fastapi.routing as routing

    async def inline(func: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        profiler.enable()
        try:
            return func(*args, **kwargs)
        finally:
            profiler.disable()

    saved = (routing.run_in_threadpool, dependency_utils.run_in_threadpool)
    setattr(routing, "run_in_threadpool", inline)
    setattr(dependency_utils, "run_in_threadpool", inline)
    try:
        yield
    finally:
        setattr(routing, "run_in_threadpool", saved[0])
        setattr(dependency_utils, "run_in_threadpool", saved[1])


def _profile_route(
    server: Any,
    trace: Any,
    user: Any,
    method: str,
    path: str,
    body: Optional[Dict],
) -> Dict[str, Any]:
    """Where a route's time goes outside the database: PROFILE_REQUESTS
    requests with the endpoint and its dependencies under cProfile, self
    time summed per package bucket, and the top functions by self and by
    cumulative time. Times are per request and inflated by the profiler,
    so read them as shares; ``wall_ms`` is the same request unprofiled."""
    import cProfile
    import pstats

    headers = {"Authorization": f"Bearer {user.jwt}"}

    def call() -> Any:
        if method == "GET":
            return server.get(path, headers=headers)
        return server.post(path, headers=headers, json=body or {})

    call()
    walls = []
    for _ in range(REPS):
        start = time.perf_counter()
        response = call()
        walls.append((time.perf_counter() - start) * 1000)
    payload = response.content
    with _inline_threadpool(cProfile.Profile()):
        call()  # warm the inline path
    profiler = cProfile.Profile()
    db_ms = 0.0
    profiled_walls = []
    with _inline_threadpool(profiler):
        for _ in range(PROFILE_REQUESTS):
            with trace.capture() as seen:
                start = time.perf_counter()
                response = call()
                profiled_walls.append((time.perf_counter() - start) * 1000)
            db_ms += sum(r["ms"] for r in seen)
    stats = getattr(pstats.Stats(profiler), "stats")
    n = PROFILE_REQUESTS
    buckets: Dict[str, float] = {}
    rows = []
    for key, (_cc, calls, tt, ct, _callers) in stats.items():
        bucket = _bucket(key[0], key[2])
        buckets[bucket] = buckets.get(bucket, 0.0) + tt
        rows.append((key, calls, tt, ct, bucket))
    total = sum(buckets.values())

    def top(index: int, count: int, only: Optional[str] = None) -> List[Dict]:
        chosen = [r for r in rows if only is None or only in r[0][0]]
        chosen.sort(key=lambda r: r[index], reverse=True)
        return [
            {
                "fn": _func_label(r[0]),
                "bucket": r[4],
                "calls": round(r[1] / n, 1),
                "self_ms": round(r[2] * 1000 / n, 3),
                "cum_ms": round(r[3] * 1000 / n, 3),
            }
            for r in chosen[:count]
        ]

    return {
        "status": response.status_code,
        "bytes": len(payload),
        "wall_ms": round(statistics.median(walls), 2),
        "profiled_wall_ms": round(statistics.median(profiled_walls), 2),
        "profiled_ms": round(total * 1000 / n, 2),
        "db_ms": round(db_ms / n, 2),
        "buckets_ms": {
            k: round(v * 1000 / n, 2)
            for k, v in sorted(buckets.items(), key=lambda kv: -kv[1])
        },
        "top_self": top(2, 40),
        "top_cum_zephyrex": top(3, 40, "zephyrex/"),
    }


@contextmanager
def _patched(patches: Dict[str, Any], base: Any) -> Iterator[None]:
    """StaticPermissions with ``patches`` in place, its filter cache cleared
    before and after."""
    saved = {name: getattr(SP, name) for name in patches}
    try:
        for name, fn in patches.items():
            setattr(SP, name, fn)
        SP.clear_permission_filter_cache(base)
        yield
    finally:
        for name, fn in saved.items():
            setattr(SP, name, fn)
        SP.clear_permission_filter_cache(base)


def _literal_cte(rows: List[Any], columns: List[Tuple[str, Any]]) -> Any:
    """``rows`` as a CTE of literal selects with ``columns``' names."""
    name = f"acc_{uuid.uuid4().hex[:6]}"
    if not rows:
        return (
            sa.select(*(sa.literal(None, kind).label(col) for col, kind in columns))
            .where(sa.false())
            .cte(name)
        )
    selects = [
        sa.select(
            *(
                sa.literal(
                    None if value is None else kind.python_type(value), kind
                ).label(col)
                for value, (col, kind) in zip(row, columns)
            )
        )
        for row in rows
    ]
    union = selects[0] if len(selects) == 1 else sa.union_all(*selects)
    return union.cte(name)


def _resolve_patches(engine: sa.Engine) -> Dict[str, Any]:
    """The accessible-teams and live-sub-teams CTEs run at build time and
    inlined as literal rows."""
    teams_cte = SP._get_admin_accessible_team_ids_cte
    sub_teams_cte = SP._live_sub_team_ids_cte

    def accessible(user_id, db, declarative_base, max_depth=5):
        cte = teams_cte(user_id, db, declarative_base, max_depth=max_depth)
        with engine.connect() as conn:
            rows = conn.execute(sa.select(cte.c.id, cte.c.role_id, cte.c.depth)).all()
        return _literal_cte(
            list(rows),
            [("id", sa.String()), ("role_id", sa.String()), ("depth", sa.Integer())],
        )

    def sub_teams(user_id, declarative_base):
        cte = sub_teams_cte(user_id, declarative_base)
        with engine.connect() as conn:
            rows = conn.execute(sa.select(cte.c.id)).all()
        return _literal_cte(list(rows), [("id", sa.String())])

    return {
        "_get_admin_accessible_team_ids_cte": accessible,
        "_live_sub_team_ids_cte": sub_teams,
    }


_LIVE_IN = re.compile(
    r"([\w.]+)\.in_\(\s*select\((\w+)\.id\)\.where\(\s*\2\.deleted_at\.is_\(None\)\s*\)\s*\)"
)
_LIVE_IN_NAMED = re.compile(r"([\w.]+)\.in_\(live_team_ids\)")


def _bench_live(team_db_cls: Any, column: Any) -> Any:
    """The team ``column`` names exists and is not deleted, as a lookup by
    its primary key."""
    live = aliased(team_db_cls)
    return sa.exists().where(sa.and_(live.id == column, live.deleted_at.is_(None)))


def _live_exists_patches() -> Dict[str, Any]:
    """The accessible-teams and live-sub-teams CTE builders with every
    ``IN (SELECT id FROM teams WHERE deleted_at IS NULL)`` rewritten as
    ``_bench_live``: their source, edited and compiled in
    StaticPermissions' namespace. Refuses (raises) when a builder has no
    such check, so a changed source cannot pass for a measured rewrite."""
    patches: Dict[str, Any] = {}
    for name in ("_get_admin_accessible_team_ids_cte", "_live_sub_team_ids_cte"):
        source = textwrap.dedent(inspect.getsource(getattr(SP, name)))
        source, direct = _LIVE_IN.subn(r"_bench_live(team_db_cls, \1)", source)
        source, named = _LIVE_IN_NAMED.subn(r"_bench_live(team_db_cls, \1)", source)
        if direct + named == 0:
            raise RuntimeError(f"{name}: no live-team IN to rewrite")
        _log("live_exists", name, "rewrote", direct + named)
        namespace = dict(vars(SP))
        namespace["_bench_live"] = _bench_live
        exec(compile(source, f"<bench {name}>", "exec"), namespace)
        patches[name] = namespace[name]
    return patches


def _grants_in(
    user_id: str,
    resource_cls: Any,
    accessible_team_ids_cte: Any,
    db: Any,
    required_permission_level: Any,
    declarative_base: Any,
) -> Any:
    """``_build_direct_permission_filter`` with its three correlated EXISTS
    written as uncorrelated ``id IN (SELECT resource_id FROM permissions
    ...)``: the same grants (user, accessible team, role held on an
    accessible team), each an indexable OR branch."""
    from zephyrex.database.HookRegistries import _acl_hooks
    from zephyrex.logic.BLL_Auth import UserTeamModel

    hook = _acl_hooks["permission_db_class"]
    if hook is None:
        return sa.literal(False)
    perm = hook(declarative_base)
    user_team = UserTeamModel.DB(declarative_base)
    resource_db_cls = SP._resolve_db_class(resource_cls, declarative_base)
    field = getattr(perm, required_permission_level.value)
    common = [
        perm.resource_type == resource_db_cls.__tablename__,
        field == True,  # noqa: E712
        SP._active(perm),
    ]
    by_user = sa.select(perm.resource_id).where(perm.user_id == user_id, *common)
    by_team = sa.select(perm.resource_id).where(
        perm.team_id.in_(sa.select(accessible_team_ids_cte.c.id)), *common
    )
    roles = (
        sa.select(user_team.role_id)
        .distinct()
        .join(
            accessible_team_ids_cte, user_team.team_id == accessible_team_ids_cte.c.id
        )
        .where(user_team.user_id == user_id)
        .where(user_team.enabled == True)  # noqa: E712
        .where(SP._active(user_team))
    )
    by_role = sa.select(perm.resource_id).where(
        perm.role_id.in_(roles),
        perm.user_id.is_(None),
        perm.team_id.is_(None),
        *common,
    )
    return sa.or_(
        resource_db_cls.id.in_(by_user),
        resource_db_cls.id.in_(by_team),
        resource_db_cls.id.in_(by_role),
    )


class TestBenchLatency(ExtensionServerMixin):
    extension_class = EXT_Conversations

    # -- seeding ---------------------------------------------------------

    def _tables(self, registry: Any) -> Dict[str, sa.Table]:
        from zephyrex.extensions.acl_rbac.BLL_ACL import PermissionModel
        from zephyrex.extensions.conversations.BLL_Conversations import (
            ConversationModel,
            ConversationUserModel,
            MessageModel,
        )
        from zephyrex.logic.BLL_Auth import (
            RoleModel,
            TeamModel,
            UserModel,
            UserTeamModel,
        )
        from zephyrex.logic.BLL_Providers import ProviderInstanceModel

        base = registry.DB.manager.Base
        models = {
            "users": UserModel,
            "teams": TeamModel,
            "memberships": UserTeamModel,
            "roles": RoleModel,
            "conversations": ConversationModel,
            "participants": ConversationUserModel,
            "messages": MessageModel,
            "permissions": PermissionModel,
            "instances": ProviderInstanceModel,
        }
        return {key: model.DB(base).__table__ for key, model in models.items()}

    def _fill(
        self, table: sa.Table, values: Dict[str, Any], i: int, pick: Callable
    ) -> Dict[str, Any]:
        row = {k: v for k, v in values.items() if k in table.c}
        row.setdefault("id", str(uuid.uuid4()))
        stamp = T0 + timedelta(seconds=i)
        for col in table.columns:
            if col.name in row:
                continue
            if col.name in ("created_at", "updated_at"):
                row[col.name] = stamp
                continue
            if (
                col.nullable
                or col.default is not None
                or col.server_default is not None
            ):
                continue
            if col.foreign_keys:
                row[col.name] = pick(next(iter(col.foreign_keys)).column.table.name)
                continue
            try:
                kind = col.type.python_type
            except NotImplementedError:
                kind = str
            if kind is bool:
                row[col.name] = False
            elif kind in (int, float):
                row[col.name] = 0
            elif kind is datetime:
                row[col.name] = stamp
            elif kind in (dict, list):
                row[col.name] = {}
            else:
                row[col.name] = f"b{col.name[:8]}-{i}-{uuid.uuid4().hex[:8]}"
        return row

    def _insert(self, engine: sa.Engine, table: sa.Table, rows: List[Dict]) -> None:
        with engine.begin() as conn:
            for start in range(0, len(rows), 2000):
                conn.execute(table.insert(), rows[start : start + 2000])

    def _seed(self, server: Any, registry: Any, engine: sa.Engine) -> Dict[str, Any]:
        t = self._tables(registry)
        ids: Dict[str, List[str]] = {}

        def pick(table_name: str) -> str:
            if table_name not in ids:
                with engine.connect() as conn:
                    ids[table_name] = [
                        str(r[0])
                        for r in conn.execute(
                            sa.text(f'SELECT id FROM "{table_name}" LIMIT 50')
                        )
                    ]
            if not ids[table_name]:
                raise RuntimeError(f"no rows in {table_name} to reference")
            return rng.choice(ids[table_name])

        with engine.connect() as conn:
            role = conn.execute(
                sa.text(
                    f'SELECT id FROM "{t["roles"].name}" WHERE name = \'user\' LIMIT 1'
                )
            ).scalar() or pick(t["roles"].name)

        b0, b1, b20 = (create_user(server) for _ in range(3))
        n = SCALE
        users = [
            self._fill(t["users"], {"email": f"bench{i}@bench.test"}, i, pick)
            for i in range(n)
        ]
        self._insert(engine, t["users"], users)
        user_ids = [u["id"] for u in users]
        _log("users", len(users))

        teams: List[Dict] = []
        trees: List[Tuple[str, List[str], List[str]]] = []
        roots = max(1, n // 7)
        for r in range(roots):
            owner = rng.choice(user_ids)
            root = self._fill(
                t["teams"],
                {"name": f"root {r}", "created_by_user_id": owner, "parent_id": None},
                len(teams),
                pick,
            )
            teams.append(root)
            mids, leaves = [], []
            for c in range(2):
                mid = self._fill(
                    t["teams"],
                    {
                        "name": f"mid {r}.{c}",
                        "created_by_user_id": owner,
                        "parent_id": root["id"],
                    },
                    len(teams),
                    pick,
                )
                teams.append(mid)
                mids.append(mid["id"])
                for g in range(2):
                    leaf = self._fill(
                        t["teams"],
                        {
                            "name": f"leaf {r}.{c}.{g}",
                            "created_by_user_id": owner,
                            "parent_id": mid["id"],
                        },
                        len(teams),
                        pick,
                    )
                    teams.append(leaf)
                    leaves.append(leaf["id"])
            trees.append((root["id"], mids, leaves))
        self._insert(engine, t["teams"], teams)
        _log("teams", len(teams))

        all_leaves = [leaf for _, _, leaves in trees for leaf in leaves]
        member_cols = t["memberships"].columns.keys()
        memberships: List[Dict[str, Any]] = []

        def member(user_id: str, team_id: str) -> None:
            values: Dict[str, Any] = {
                "user_id": user_id,
                "team_id": team_id,
                "role_id": role,
                "created_by_user_id": user_id,
            }
            if "enabled" in member_cols:
                values["enabled"] = True
            memberships.append(
                self._fill(t["memberships"], values, len(memberships), pick)
            )

        for i, user_id in enumerate(user_ids):
            member(user_id, all_leaves[i % len(all_leaves)])
        member(b1.id, trees[0][2][0])  # 3 levels: root > mid > leaf
        for leaf_id in all_leaves[1:21]:
            member(b20.id, leaf_id)
        self._insert(engine, t["memberships"], memberships)
        _log("memberships", len(memberships))

        conversations: List[Dict[str, Any]] = []
        participants: List[Dict[str, Any]] = []
        permissions: List[Dict[str, Any]] = []
        mine: Dict[str, List[str]] = {b0.id: [], b1.id: [], b20.id: []}

        def grant(conversation_id: str, user_id: str) -> None:
            permissions.append(
                self._fill(
                    t["permissions"],
                    {
                        "resource_type": t["conversations"].name,
                        "resource_id": conversation_id,
                        "user_id": user_id,
                        "team_id": None,
                        "role_id": None,
                        "can_view": True,
                        "can_edit": True,
                        "created_by_user_id": user_id,
                    },
                    len(permissions),
                    pick,
                )
            )
            participants.append(
                self._fill(
                    t["participants"],
                    {"conversation_id": conversation_id, "user_id": user_id},
                    len(participants),
                    pick,
                )
            )

        for i in range(n):
            owner = rng.choice(user_ids)
            other = rng.choice(user_ids)
            if i < OWNED:
                owner = b1.id
            elif i < OWNED + 100:
                owner = b20.id
            row = self._fill(
                t["conversations"],
                {
                    "name": f"conv {i}",
                    "user_id": owner,
                    "team_id": None,
                    "created_by_user_id": owner,
                },
                i,
                pick,
            )
            conversations.append(row)
            grant(row["id"], owner)
            grant(row["id"], other)
            if owner in mine:
                mine[owner].append(row["id"])
        # Team-shared grants, so the team branch has rows to find.
        for i in range(n // 10):
            permissions.append(
                self._fill(
                    t["permissions"],
                    {
                        "resource_type": t["conversations"].name,
                        "resource_id": conversations[rng.randrange(n)]["id"],
                        "user_id": None,
                        "team_id": rng.choice(all_leaves),
                        "role_id": None,
                        "can_view": True,
                        "created_by_user_id": rng.choice(user_ids),
                    },
                    len(permissions),
                    pick,
                )
            )
        self._insert(engine, t["conversations"], conversations)
        self._insert(engine, t["participants"], participants)
        self._insert(engine, t["permissions"], permissions)
        _log("conversations", len(conversations), "permissions", len(permissions))

        hot = mine[b1.id][0]
        messages = []
        for i in range(5 * n):
            conversation = hot if i < 2000 else conversations[i % n]["id"]
            messages.append(
                self._fill(
                    t["messages"],
                    {
                        "conversation_id": conversation,
                        "content": f"message {i}",
                        "user_id": rng.choice(user_ids),
                        "parent_id": None,
                        "created_by_user_id": rng.choice(user_ids),
                    },
                    i,
                    pick,
                )
            )
        self._insert(engine, t["messages"], messages)
        _log("messages", len(messages))

        instances = []
        try:
            for i in range(n // 5):
                owner = b1.id if i < 5 else rng.choice(user_ids)
                instances.append(
                    self._fill(
                        t["instances"],
                        {
                            "name": f"instance {i}",
                            "user_id": owner,
                            "team_id": None,
                            "created_by_user_id": owner,
                        },
                        i,
                        pick,
                    )
                )
            self._insert(engine, t["instances"], instances)
        except Exception as exc:
            _log("instances skipped:", type(exc).__name__, str(exc)[:300])
            instances = []
        _log("instances", len(instances))

        return {
            "b0": b0,
            "b1": b1,
            "b20": b20,
            "hot": hot,
            "conversation": mine[b1.id][1],
            "owned": mine[b1.id],
            "message": messages[0]["id"],
            "leaf": trees[0][2][0],
            "root": trees[0][0],
            "instance": instances[0]["id"] if instances else None,
            "role": role,
            "tables": {k: v.name for k, v in t.items()},
            "rows": {
                "users": len(users),
                "teams": len(teams),
                "memberships": len(memberships),
                "conversations": len(conversations),
                "participants": len(participants),
                "permissions": len(permissions),
                "messages": len(messages),
                "instances": len(instances),
            },
        }

    # -- measuring -------------------------------------------------------

    def _request(
        self,
        server: Any,
        trace: _Trace,
        engine: sa.Engine,
        user: Any,
        method: str,
        path: str,
        body: Optional[Dict] = None,
        plans: bool = True,
    ) -> Dict[str, Any]:
        headers = {"Authorization": f"Bearer {user.jwt}"}

        def call() -> Any:
            if method == "GET":
                return server.get(path, headers=headers)
            return server.post(path, headers=headers, json=body or {})

        call()  # warm (filter cache, statement cache)
        totals, dbs, counts = [], [], []
        stmts: List[Dict[str, Any]] = []
        status = None
        size = None
        for _ in range(REPS):
            with trace.capture() as rows:
                start = time.perf_counter()
                response = call()
                totals.append((time.perf_counter() - start) * 1000)
            status = response.status_code
            dbs.append(sum(r["ms"] for r in rows))
            counts.append(len(rows))
            stmts = list(rows)
            try:
                payload = response.json()
                lists = [v for v in payload.values() if isinstance(v, list)]
                size = len(lists[0]) if lists else (1 if payload else 0)
            except Exception:
                size = None
        result: Dict[str, Any] = {
            "method": method,
            "path": path,
            "status": status,
            "rows_returned": size,
            "statements": counts[-1],
            "ms_median": round(statistics.median(totals), 2),
            "db_ms_median": round(statistics.median(dbs), 2),
            "kinds": {},
        }
        for row in stmts:
            kind = row["sql"].split(None, 1)[0].upper()
            result["kinds"][kind] = result["kinds"].get(kind, 0) + 1
        if stmts:
            slowest = max(stmts, key=lambda r: r["ms"])
            result["slowest_ms"] = round(slowest["ms"], 2)
            result["slowest_sql"] = slowest["sql"]
            result["slowest_params"] = [str(p)[:60] for p in (slowest["params"] or ())]
            if plans:
                result["slowest_plan"] = _plan(
                    engine, slowest["sql"], slowest["params"]
                )
                result["slowest_flags"] = _flags(result["slowest_plan"])
                seen: Dict[str, Dict[str, Any]] = {}
                for row in stmts:
                    key = _shape(row["sql"])
                    if key in seen:
                        seen[key]["n"] += 1
                        continue
                    plan = _plan(engine, row["sql"], row["params"])
                    seen[key] = {
                        "n": 1,
                        "ms": round(row["ms"], 3),
                        "flags": _flags(plan),
                    }
                result["distinct"] = [
                    {"shape": k, **v}
                    for k, v in seen.items()
                    if v["flags"] or v["n"] > 1
                ]
        return result

    def _routes(self, s: Dict[str, Any]) -> List[Tuple[str, Any, str, str, Any]]:
        b1 = s["b1"]
        routes = [
            ("user.list", b1, "GET", "/v1/user", None),
            ("team.list", b1, "GET", "/v1/team", None),
            ("team.get(root)", b1, "GET", f"/v1/team/{s['root']}", None),
            (
                "team.search",
                b1,
                "POST",
                "/v1/team/search",
                {"team": {"name": {"inc": "leaf 0"}}},
            ),
            ("team.members", b1, "GET", f"/v1/team/{s['leaf']}/user", None),
            ("conversation.list", b1, "GET", "/v1/conversation", None),
            (
                "conversation.get",
                b1,
                "GET",
                f"/v1/conversation/{s['conversation']}",
                None,
            ),
            (
                "conversation.search",
                b1,
                "POST",
                "/v1/conversation/search",
                {"conversation": {"name": {"inc": "conv 1"}}},
            ),
            (
                "message.list(hot conv)",
                b1,
                "GET",
                f"/v1/message?conversation_id={s['hot']}",
                None,
            ),
            ("message.list", b1, "GET", "/v1/message", None),
            ("permission.list", b1, "GET", "/v1/permission", None),
            ("provider_instance.list", b1, "GET", "/v1/provider/instance", None),
        ]
        if s["instance"]:
            routes.append(
                (
                    "provider_instance.get",
                    b1,
                    "GET",
                    f"/v1/provider/instance/{s['instance']}",
                    None,
                )
            )
        return routes

    def _filter_alone(
        self,
        registry: Any,
        engine: sa.Engine,
        s: Dict[str, Any],
        trace: "_Trace",
        plans: bool = True,
    ) -> List[Dict[str, Any]]:
        from zephyrex.extensions.conversations.BLL_Conversations import (
            ConversationModel,
            MessageModel,
        )
        from zephyrex.logic.BLL_Auth import TeamModel, UserModel

        base = registry.DB.manager.Base
        out = []
        for model in (ConversationModel, MessageModel, UserModel, TeamModel):
            db_cls = model.DB(base)
            for who in ("b0", "b1", "b20"):
                user = s[who]
                SP.clear_permission_filter_cache(base)
                start = time.perf_counter()
                where = SP.generate_permission_filter(
                    user.id, db_cls, cast(Any, None), base, SP.PermissionType.VIEW
                )
                build_ms = (time.perf_counter() - start) * 1000
                for label, stmt in (
                    (
                        "count",
                        sa.select(sa.func.count()).select_from(db_cls).where(where),
                    ),
                    ("page50", sa.select(db_cls.id).where(where).limit(50)),
                ):
                    times, rows = [], None
                    with engine.connect() as conn:
                        with trace.capture() as seen:
                            conn.execute(stmt).all()
                        for _ in range(REPS):
                            t = time.perf_counter()
                            rows = conn.execute(stmt).all()
                            times.append((time.perf_counter() - t) * 1000)
                    entry = {
                        "table": db_cls.__tablename__,
                        "user": who,
                        "query": label,
                        "build_ms": round(build_ms, 2),
                        "ms_median": round(statistics.median(times), 2),
                        "result": (
                            rows[0][0] if label == "count" and rows else len(rows or [])
                        ),
                    }
                    if plans and seen:
                        plan = _plan(engine, seen[0]["sql"], seen[0]["params"])
                        entry["plan"] = plan
                        entry["flags"] = _flags(plan)
                        entry["sql_chars"] = len(seen[0]["sql"])
                    out.append(entry)
        return out

    def _filter_models(self, registry: Any) -> List[Any]:
        from zephyrex.extensions.conversations.BLL_Conversations import (
            ConversationModel,
            MessageModel,
        )
        from zephyrex.logic.BLL_Auth import TeamModel, UserModel

        base = registry.DB.manager.Base
        return [
            model.DB(base)
            for model in (ConversationModel, MessageModel, UserModel, TeamModel)
        ]

    def _id_sets(
        self, registry: Any, engine: sa.Engine, s: Dict[str, Any]
    ) -> Dict[str, frozenset]:
        """Every id each test user's VIEW filter admits, per table: what a
        rewrite of the filter must leave unchanged."""
        base = registry.DB.manager.Base
        out: Dict[str, frozenset] = {}
        for db_cls in self._filter_models(registry):
            for who in ("b0", "b1", "b20"):
                SP.clear_permission_filter_cache(base)
                where = SP.generate_permission_filter(
                    s[who].id, db_cls, cast(Any, None), base, SP.PermissionType.VIEW
                )
                with engine.connect() as conn:
                    found: List[Any] = list(
                        conn.execute(sa.select(db_cls.id).where(where)).scalars()
                    )
                    out[f"{db_cls.__tablename__}/{who}"] = frozenset(map(str, found))
        return out

    def _resolve_costs(
        self, registry: Any, engine: sa.Engine, s: Dict[str, Any]
    ) -> Dict[str, Any]:
        """What resolving a user's teams costs as its own statement: the
        accessible-teams CTE and the live sub-teams CTE, each selected."""
        base = registry.DB.manager.Base
        out: Dict[str, Any] = {}
        for who in ("b0", "b1", "b20"):
            for label, cte in (
                (
                    "accessible",
                    SP._get_admin_accessible_team_ids_cte(
                        s[who].id, None, base, max_depth=5
                    ),
                ),
                ("sub_teams", SP._live_sub_team_ids_cte(s[who].id, base)),
            ):
                stmt = sa.select(cte.c.id)
                times = []
                rows: List[Any] = []
                with engine.connect() as conn:
                    conn.execute(stmt).all()
                    for _ in range(REPS):
                        t = time.perf_counter()
                        rows = list(conn.execute(stmt).all())
                        times.append((time.perf_counter() - t) * 1000)
                out[f"{label}/{who}"] = {
                    "rows": len(rows),
                    "ms_median": round(statistics.median(times), 3),
                }
        return out

    def _indexes(self, engine: sa.Engine, tables: Dict[str, str]) -> Dict[str, List]:
        out = {}
        inspector = sa.inspect(engine)
        for name in tables.values():
            out[name] = [
                {"name": ix["name"], "cols": ix["column_names"], "unique": ix["unique"]}
                for ix in inspector.get_indexes(name)
            ]
        return out

    @pytest.mark.timeout(3 * 3600)
    def _denials(
        self,
        registry: Any,
        engine: sa.Engine,
        s: Dict[str, Any],
        timing: Callable[[], Dict[str, Any]],
    ) -> Dict[str, Any]:
        """What the explicit noes cost: each measured four times, in turn, so
        that a machine warming up does not favour the last."""
        from zephyrex.extensions.acl_rbac.BLL_ACL import AccessDenialModel

        base = registry.DB.manager.Base
        t = self._tables(registry)
        table = AccessDenialModel.DB(base).__table__
        rule = SP._denial_class

        # The table's class, not the rule alone: a request reads who is
        # denied what with its team reach, which "without" must not do.
        def switched(denial_class: Any) -> None:
            setattr(SP, "_denial_class", denial_class)
            SP.clear_permission_filter_cache(base)

        def timed(label: str, denial_class: Any) -> Dict[str, Any]:
            switched(denial_class)
            try:
                found = timing()
            finally:
                switched(rule)
            _log("denials", label, "done")
            return found

        def nothing(_: Any) -> None:
            return None

        out: Dict[str, Any] = {}

        def compared(without: str, within: str) -> None:
            pair = [(without, nothing), (within, rule)]
            for turn in range(1, 5):
                for label, denial_class in pair if turn % 2 else reversed(pair):
                    out[f"{label} {turn}"] = timed(label, denial_class)

        def analyze() -> None:
            if engine.dialect.name == "postgresql":
                with engine.begin() as conn:
                    conn.exec_driver_sql("ANALYZE")

        compared("without the rule", "no denials")
        # Not the reader's own conversations: no denial binds their owner.
        conv, users = t["conversations"], t["users"]
        with engine.connect() as conn:
            conversations, others = (
                [str(r[0]) for r in conn.execute(query.limit(DENIALS))]
                for query in (
                    sa.select(conv.c.id).where(conv.c.created_by_user_id != s["b1"].id),
                    sa.select(users.c.id),
                )
            )
        rows = [
            self._fill(
                table,
                {
                    "resource_type": t["conversations"].name,
                    "resource_id": conversations[i % len(conversations)],
                    "user_id": (s["b1"].id if i % 10 == 0 else others[i % len(others)]),
                    "team_id": None,
                    "role_id": None,
                    "deny_view": True,
                },
                i,
                lambda name: "",
            )
            for i in range(DENIALS)
        ]
        self._insert(engine, table, rows)
        analyze()
        compared("without, reader named", f"{DENIALS} denials")
        # Most people in an app that uses denials: some exist, none is theirs.
        me = s["b1"].id
        someone = next(user_id for user_id in others if user_id != me)
        with engine.begin() as conn:
            conn.execute(
                sa.update(table).where(table.c.user_id == me).values(user_id=someone)
            )
        analyze()
        compared("without, reader not named", "reader not named")
        return out

    def test_bench_latency(self, server: Any, model_registry: Any) -> None:
        session = model_registry.DB.manager.get_session()
        engine = cast(sa.Engine, session.get_bind())
        session.close()
        _log("engine", engine.url.render_as_string(hide_password=True))
        start = time.perf_counter()
        s = self._seed(server, model_registry, engine)
        if engine.dialect.name == "postgresql":
            # Plans on fresh tables rest on default row estimates; a live
            # database has statistics, so the bench takes them too.
            with engine.begin() as conn:
                conn.exec_driver_sql("ANALYZE")
        report: Dict[str, Any] = {
            "seed_s": round(time.perf_counter() - start, 1),
            "rows": s["rows"],
            "tables": s["tables"],
            "reps": REPS,
        }
        _log("seeded in", report["seed_s"], "s", s["rows"])
        report["indexes"] = self._indexes(engine, s["tables"])

        trace = _Trace()
        event.listen(engine, "before_cursor_execute", trace.before)
        event.listen(engine, "after_cursor_execute", trace.after)

        def measure_routes(plans: bool) -> Dict[str, Any]:
            out = {}
            for label, user, method, path, body in self._routes(s):
                try:
                    out[label] = self._request(
                        server, trace, engine, user, method, path, body, plans
                    )
                except Exception as exc:
                    out[label] = {"error": f"{type(exc).__name__}: {exc}"[:400]}
                row = out[label]
                _log(
                    label,
                    row.get("status"),
                    row.get("statements"),
                    row.get("ms_median"),
                    row.get("db_ms_median"),
                )
            return out

        def save() -> None:
            with open(os.path.join(OUT, f"{TAG}.json"), "w") as handle:
                json.dump(report, handle, indent=1, default=str)

        report["routes"] = measure_routes(True)
        save()

        def timing() -> Dict[str, Any]:
            routes = {}
            for label, user, method, path, body in self._routes(s):
                try:
                    row = self._request(
                        server, trace, engine, user, method, path, body, plans=False
                    )
                    routes[label] = {
                        k: row.get(k)
                        for k in (
                            "ms_median",
                            "db_ms_median",
                            "statements",
                            "slowest_ms",
                        )
                    }
                except Exception as exc:
                    routes[label] = {"error": str(exc)[:200]}
            filt = {
                f"{e['table']}/{e['user']}/{e['query']}": e["ms_median"]
                for e in self._filter_alone(
                    model_registry, engine, s, trace, plans=False
                )
            }
            return {"routes": routes, "filter": filt}

        if _want("denials"):
            report["denials"] = self._denials(model_registry, engine, s, timing)
            save()

        if _want("chronos"):
            # Chronos's read shape: every page of an owner-scoped list, offset
            # walked 100 at a time until has_more is false; then the keyset walk.
            def walk(
                first: str, next_query: Callable[[Dict[str, Any], int], Optional[str]]
            ) -> Dict[str, Any]:
                headers = {"Authorization": f"Bearer {s['b1'].jwt}"}
                pages: List[Dict[str, Any]] = []
                statements, rows = 0, 0
                query: Optional[str] = first
                start = time.perf_counter()
                while query is not None and len(pages) < 200:
                    with trace.capture() as seen:
                        t = time.perf_counter()
                        response = server.get(
                            f"/v1/conversation?{query}", headers=headers
                        )
                        ms = (time.perf_counter() - t) * 1000
                    body = response.json() if response.status_code == 200 else {}
                    got = len(body.get("conversations", []) or [])
                    pages.append(
                        {
                            "status": response.status_code,
                            "rows": got,
                            "ms": round(ms, 2),
                            "statements": len(seen),
                            "db_ms": round(sum(r["ms"] for r in seen), 2),
                        }
                    )
                    statements += len(seen)
                    rows += got
                    if response.status_code != 200:
                        break
                    query = next_query(body.get("pagination") or {}, rows)
                return {
                    "pages": len(pages),
                    "rows": rows,
                    "statements": statements,
                    "ms_total": round((time.perf_counter() - start) * 1000, 1),
                    "first_page": pages[0] if pages else None,
                    "last_page": pages[-1] if pages else None,
                    "per_page": pages,
                }

            chronos: Dict[str, Any] = {}
            try:
                chronos["offset walk"] = walk(
                    "offset=0&limit=100",
                    lambda meta, rows: (
                        f"offset={rows}&limit=100" if meta.get("has_more") else None
                    ),
                )
                chronos["cursor walk"] = walk(
                    "cursor=&limit=100",
                    lambda meta, rows: (
                        f"cursor={meta['next_cursor']}&limit=100"
                        if meta.get("has_more") and meta.get("next_cursor")
                        else None
                    ),
                )
            except Exception as exc:
                chronos["walk error"] = f"{type(exc).__name__}: {exc}"[:400]
            # The hot write: PUT with If-Match on an owned record (then the client
            # re-reads the list, measured above).
            try:
                headers = {"Authorization": f"Bearer {s['b1'].jwt}"}
                url = f"/v1/conversation/{s['conversation']}"
                puts = []
                for rep in range(REPS + 1):
                    match = current_if_match(server, url, headers)
                    with trace.capture() as seen:
                        t = time.perf_counter()
                        response = server.put(
                            url,
                            headers={**headers, **match},
                            json={"conversation": {"name": f"renamed {rep}"}},
                        )
                        ms = (time.perf_counter() - t) * 1000
                    if rep:
                        puts.append(
                            {
                                "status": response.status_code,
                                "ms": ms,
                                "statements": len(seen),
                                "kinds": dict(
                                    (
                                        k,
                                        sum(
                                            1
                                            for r in seen
                                            if r["sql"].split(None, 1)[0].upper() == k
                                        ),
                                    )
                                    for k in {
                                        r["sql"].split(None, 1)[0].upper() for r in seen
                                    }
                                ),
                                "slowest": (
                                    max(seen, key=lambda r: r["ms"])["sql"][:300]
                                    if seen
                                    else None
                                ),
                            }
                        )
                chronos["put"] = {
                    "status": puts[-1]["status"],
                    "ms_median": round(statistics.median(p["ms"] for p in puts), 2),
                    "statements": puts[-1]["statements"],
                    "kinds": puts[-1]["kinds"],
                    "slowest": puts[-1]["slowest"],
                }
            except Exception as exc:
                chronos["put error"] = f"{type(exc).__name__}: {exc}"[:400]
            report["chronos_shape"] = chronos

            # Polling for what changed since t: a plain updated_at > t list, and
            # the manager's changes() feed (coalesce of the change stamps), with
            # no index, (updated_at), (user_id, updated_at) and the coalesce
            # expression. A few rows (some the user's own) changed after t.
            from zephyrex.extensions.conversations.BLL_Conversations import (
                ConversationManager,
            )

            conv_table = s["tables"]["conversations"]
            later = T0 + timedelta(days=30)
            touched = s["owned"][-5:]
            with engine.begin() as conn:
                conn.execute(
                    sa.text(
                        f'UPDATE "{conv_table}" SET updated_at = :t WHERE id IN :ids'
                    ).bindparams(sa.bindparam("ids", expanding=True)),
                    {"t": later, "ids": touched},
                )
                conn.execute(
                    sa.text(
                        f'UPDATE "{conv_table}" SET updated_at = :t WHERE id IN '
                        f'(SELECT id FROM "{conv_table}" ORDER BY created_at DESC LIMIT 20)'
                    ),
                    {"t": later},
                )
            since = later - timedelta(seconds=1)
            manager = ConversationManager(
                requester_id=s["b1"].id, model_registry=model_registry
            )
            db_cls = manager.DB
            polls: Dict[str, Callable[[], Any]] = {
                "list updated_at > t": lambda: manager.list(
                    filters=[db_cls.updated_at > since]
                ),
                "list updated_at > t, page 100": lambda: manager.list(
                    filters=[db_cls.updated_at > since], limit=100
                ),
                "changes(since=t)": lambda: manager.changes(since=since),
                "GET ?updated_at__after=t": lambda: server.get(
                    "/v1/conversation",
                    params={"updated_at__after": since.isoformat()},
                    headers={"Authorization": f"Bearer {s['b1'].jwt}"},
                ),
            }
            stamps = ", ".join(
                name
                for name in ("deleted_at", "updated_at", "created_at")
                if name in db_cls.__table__.c
            )
            poll_indexes = [
                ("none", None),
                ("(updated_at)", "updated_at"),
                ("(user_id, updated_at)", "user_id, updated_at"),
                ("(coalesce stamps)", f"coalesce({stamps})"),
                ("(user_id, coalesce stamps)", f"user_id, coalesce({stamps})"),
            ]
            polling: Dict[str, Any] = {"touched_own": len(touched), "touched_other": 20}
            for label, poll_cols in poll_indexes:
                poll_ix = "bench_poll_" + re.sub(r"\W+", "_", label).strip("_")
                if poll_cols:
                    with engine.begin() as conn:
                        conn.exec_driver_sql(
                            f'CREATE INDEX "{poll_ix}" ON "{conv_table}" ({poll_cols})'
                        )
                polling[label] = {}
                for name, call in polls.items():
                    try:
                        with trace.capture() as seen:
                            got = call()
                        times = []
                        for _ in range(REPS):
                            t = time.perf_counter()
                            call()
                            times.append((time.perf_counter() - t) * 1000)
                        slowest = max(seen, key=lambda r: r["ms"]) if seen else None
                        plan = (
                            _plan(engine, slowest["sql"], slowest["params"])
                            if slowest
                            else []
                        )
                        if hasattr(got, "status_code"):
                            body = got.json() if got.status_code == 200 else {}
                            rows = (
                                body.get("conversations") or []
                                if isinstance(body, dict)
                                else []
                            )
                            if got.status_code != 200:
                                rows = [f"status {got.status_code}"]
                        else:
                            rows = got.changes if hasattr(got, "changes") else got
                        polling[label][name] = {
                            "rows": len(rows),
                            "ms_median": round(statistics.median(times), 2),
                            "statements": len(seen),
                            "slowest_ms": round(slowest["ms"], 2) if slowest else None,
                            "plan": plan,
                            "flags": _flags(plan),
                        }
                        if label == "none":
                            polling[label][name]["sql"] = (
                                slowest["sql"] if slowest else None
                            )
                    except Exception as exc:
                        polling[label][name] = {
                            "error": f"{type(exc).__name__}: {exc}"[:300]
                        }
                if poll_cols:
                    _drop(engine, poll_ix)
                polling[f"{label} leftover"] = _bench_indexes(engine)
                _log(
                    "polling",
                    label,
                    {k: v.get("ms_median") for k, v in polling[label].items()},
                )
            report["polling"] = polling
            save()
            _log(
                "chronos shape",
                {
                    k: (
                        (v.get("pages"), v.get("ms_total"))
                        if isinstance(v, dict) and "pages" in v
                        else v
                    )
                    for k, v in chronos.items()
                    if k != "put"
                },
            )
            save()
        report["filter"] = self._filter_alone(model_registry, engine, s, trace)
        save()

        if _want("sweep"):
            # N+1: statements against page size.
            sweep: Dict[str, Dict[str, Any]] = {}
            for label, path in (
                ("user.list", "/v1/user"),
                ("team.list", "/v1/team"),
                ("conversation.list", "/v1/conversation"),
                ("message.list(hot conv)", f"/v1/message?conversation_id={s['hot']}"),
                ("permission.list", "/v1/permission"),
                ("provider_instance.list", "/v1/provider/instance"),
            ):
                sweep[label] = {}
                for size in (1, 10, 50, 100):
                    sep = "&" if "?" in path else "?"
                    for style in ("limit", "page_size"):
                        q = (
                            f"{sep}limit={size}"
                            if style == "limit"
                            else f"{sep}page=1&page_size={size}"
                        )
                        try:
                            row = self._request(
                                server,
                                trace,
                                engine,
                                s["b1"],
                                "GET",
                                path + q,
                                plans=False,
                            )
                            sweep[label][f"{style}={size}"] = {
                                k: row.get(k)
                                for k in (
                                    "status",
                                    "rows_returned",
                                    "statements",
                                    "ms_median",
                                    "kinds",
                                )
                            }
                        except Exception as exc:
                            sweep[label][f"{style}={size}"] = {"error": str(exc)[:200]}
            report["page_sweep"] = sweep
            save()

        if _want("order"):
            # Default ORDER BY: the same list sorted by id, and by created_at.
            order: Dict[str, Dict[str, Any]] = {}
            for label, path in (
                ("user.list", "/v1/user"),
                ("team.list", "/v1/team"),
                ("conversation.list", "/v1/conversation"),
                ("message.list(hot conv)", f"/v1/message?conversation_id={s['hot']}"),
                ("permission.list", "/v1/permission"),
            ):
                order[label] = {}
                for sort in ("", "sort_by=id", "sort_by=created_at"):
                    sep = "&" if "?" in path else "?"
                    full = path + (sep + sort if sort else "")
                    try:
                        row = self._request(
                            server, trace, engine, s["b1"], "GET", full, plans=True
                        )
                    except Exception as exc:
                        row = {"error": str(exc)[:200]}
                    order[label][sort or "unsorted"] = {
                        k: row.get(k)
                        for k in (
                            "status",
                            "statements",
                            "ms_median",
                            "db_ms_median",
                            "slowest_ms",
                            "slowest_flags",
                            "error",
                        )
                    }
            report["order_by"] = order
            save()

        if _want("whatif"):
            # Candidate indexes, one at a time, then all together.
            tn = s["tables"]
            candidates = [
                (
                    "permissions(resource_type, resource_id)",
                    tn["permissions"],
                    ["resource_type", "resource_id"],
                ),
                (
                    "permissions(user_id, resource_type, resource_id)",
                    tn["permissions"],
                    ["user_id", "resource_type", "resource_id"],
                ),
                (
                    "permissions(team_id, resource_type, resource_id)",
                    tn["permissions"],
                    ["team_id", "resource_type", "resource_id"],
                ),
                (
                    "memberships(user_id, team_id)",
                    tn["memberships"],
                    ["user_id", "team_id"],
                ),
                (
                    "memberships(team_id, user_id)",
                    tn["memberships"],
                    ["team_id", "user_id"],
                ),
                (
                    "teams(parent_id, deleted_at)",
                    tn["teams"],
                    ["parent_id", "deleted_at"],
                ),
                (
                    "messages(conversation_id, created_at)",
                    tn["messages"],
                    ["conversation_id", "created_at"],
                ),
                ("messages(created_at)", tn["messages"], ["created_at"]),
                ("conversations(created_at)", tn["conversations"], ["created_at"]),
                (
                    "participants(user_id, conversation_id)",
                    tn["participants"],
                    ["user_id", "conversation_id"],
                ),
            ]

            whatif: Dict[str, Any] = {"baseline": timing()}
            save()
            made: List[Tuple[str, str, List[str]]] = []
            for label, table, cols in candidates:
                name = "bench_ix_" + re.sub(r"\W+", "_", label).strip("_")[:50]
                try:
                    with engine.begin() as conn:
                        conn.exec_driver_sql(
                            f'CREATE INDEX "{name}" ON "{table}" ({", ".join(cols)})'
                        )
                except Exception as exc:
                    whatif[label] = {"error": str(exc)[:200]}
                    continue
                whatif[label] = timing()
                _drop(engine, name)
                whatif[label]["leftover"] = _bench_indexes(engine)
                made.append((name, table, cols))
                _log("whatif", label)
                report["whatif"] = whatif
                save()
            with engine.begin() as conn:
                for name, table, cols in made:
                    conn.exec_driver_sql(
                        f'CREATE INDEX "{name}" ON "{table}" ({", ".join(cols)})'
                    )
            whatif["all candidates"] = timing()
            for name, table, cols in made:
                _drop(engine, name)
            whatif["leftover"] = _bench_indexes(engine)
            report["whatif"] = whatif
            save()

        # Filter variants (prototypes of the permission-filter rewrites, all
        # monkeypatched here; the code is untouched):
        #   resolve: the accessible teams (and live sub-teams) run once per
        #     filter build and inlined as literal rows (one statement a
        #     request, if done per request: its cost is in "resolve_ms");
        #   live_exists: the live-team checks as an EXISTS on the teams
        #     primary key, in place of IN over every live team;
        #   grants_in: the three grant EXISTS as uncorrelated IN on
        #     permissions, so every OR branch can use an index;
        # alone and combined. Each must find the same ids as the code does,
        # for every filter query ("ids_equal").
        if _want("variants") or _want("analyze"):
            baseline_ids = self._id_sets(model_registry, engine, s)
            report["resolve_ms"] = self._resolve_costs(model_registry, engine, s)
            variants: Dict[str, Dict[str, Any]] = {
                "resolve": _resolve_patches(engine),
                "grants_in": {"_build_direct_permission_filter": _grants_in},
            }
            try:
                variants["live_exists"] = _live_exists_patches()
            except Exception as exc:
                report["live_exists_error"] = f"{type(exc).__name__}: {exc}"[:400]
            combos = [
                names
                for names in (
                    ("resolve",),
                    ("live_exists",),
                    ("grants_in",),
                    ("resolve", "grants_in"),
                    ("live_exists", "grants_in"),
                )
                if all(name in variants for name in names)
                and (COMBOS is None or "+".join(names) in COMBOS)
            ]

            def run_variant(names: Tuple[str, ...], plans: bool) -> Dict[str, Any]:
                patches: Dict[str, Any] = {}
                for name in names:
                    patches.update(variants[name])
                with _patched(patches, model_registry.DB.manager.Base):
                    ids = self._id_sets(model_registry, engine, s)
                    out: Dict[str, Any] = (
                        timing()
                        if not plans
                        else {
                            "routes": measure_routes(True),
                            "filter": self._filter_alone(
                                model_registry, engine, s, trace
                            ),
                        }
                    )
                equal = {key: ids[key] == baseline_ids[key] for key in baseline_ids}
                out["ids_equal"] = equal
                out["all_ids_equal"] = all(equal.values())
                return out

            if _want("variants"):
                found: Dict[str, Any] = {"baseline": timing()}
                for names in combos:
                    label = "+".join(names)
                    try:
                        found[label] = run_variant(names, plans=True)
                    except Exception as exc:
                        found[label] = {"error": f"{type(exc).__name__}: {exc}"[:600]}
                    _log("variant", label, found[label].get("all_ids_equal"))
                    report["variants"] = found
                    save()

            if _want("analyze"):
                with engine.begin() as conn:
                    conn.exec_driver_sql("ANALYZE")
                analyzed: Dict[str, Any] = {"baseline": timing()}
                # Saved before the combinations, so BENCH_COMBOS=none keeps it.
                report["analyzed"] = analyzed
                save()
                for names in combos:
                    label = "+".join(names)
                    try:
                        analyzed[label] = run_variant(names, plans=False)
                    except Exception as exc:
                        analyzed[label] = {
                            "error": f"{type(exc).__name__}: {exc}"[:600]
                        }
                    _log("analyzed", label)
                    report["analyzed"] = analyzed
                    save()

        if _want("jit") and engine.dialect.name == "postgresql":
            with engine.connect() as conn:
                report["jit_settings"] = {
                    name: conn.exec_driver_sql(f"SHOW {name}").scalar()
                    for name in ("jit", "jit_above_cost", "jit_inline_above_cost")
                }
            jit_report: Dict[str, Any] = {}
            for label, user, method, path, body in self._routes(s):
                headers = {"Authorization": f"Bearer {user.jwt}"}
                with trace.capture() as seen:
                    if method == "GET":
                        server.get(path, headers=headers)
                    else:
                        server.post(path, headers=headers, json=body or {})
                shapes: Dict[str, Dict[str, Any]] = {}
                for row in seen:
                    key = _shape(row["sql"])
                    if key in shapes or not _is_read(row["sql"]):
                        continue
                    shapes[key] = {
                        "sql_chars": len(row["sql"]),
                        **_jit_profile(engine, row["sql"], row["params"]),
                    }
                jit_report[label] = {
                    "statements": len(seen),
                    "reads_profiled": len(shapes),
                    "shapes": shapes,
                }
                _log("jit", label, len(shapes))
                report["jit"] = jit_report
                save()

        if _want("profile"):
            profiles: Dict[str, Any] = {}
            for label, user, method, path, body in self._routes(s):
                if label not in PROFILE_ROUTES:
                    continue
                try:
                    profiles[label] = _profile_route(
                        server, trace, user, method, path, body
                    )
                except Exception as exc:
                    profiles[label] = {"error": f"{type(exc).__name__}: {exc}"[:400]}
                _log("profile", label, profiles[label].get("buckets_ms"))
                report["profile"] = profiles
                save()

        event.remove(engine, "before_cursor_execute", trace.before)
        event.remove(engine, "after_cursor_execute", trace.after)
        _log("done")
