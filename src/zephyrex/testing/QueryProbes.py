# SPDX-License-Identifier: AGPL-3.0-or-later
"""Query scaling probes: a custom route must do the same database work
however much unrelated data the database holds.

rpg-ai (2026-12-10) read whole tables and filtered them in Python inside a
route and an ability. Each call ran few queries, so no list scalability
test saw it; the rows it read grew with every other campaign. A probe calls
one route with inputs its test declares, then grows the extension's data
with :func:`zephyrex.testing.WorldCopy.copy_world` (the same people with
more of everything) and calls it again. The statements it runs and the rows
it reads (``zephyrex.lib.QueryBudget``) must not grow with the copies.

Every custom route of the class under test has a probe or a recorded
reason it has none (``query_probes_pending``); a route with neither fails,
so none is skipped in silence.
"""

from __future__ import annotations

import inspect
import json
from contextlib import contextmanager
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import (
    Any,
    Callable,
    Dict,
    FrozenSet,
    Iterable,
    Iterator,
    List,
    Mapping,
    Optional,
)

from zephyrex.lib.CustomRoute import CustomRouteSpec
from zephyrex.lib.QueryBudget import QueryReport, collect_reports

_ENDPOINT_QUALNAME = "_make_rest_endpoint.<locals>.endpoint"

# How many copies of the world the second call sees.
PROBE_COPIES = 6


@dataclass(frozen=True)
class CustomRoute:
    """One mounted custom route."""

    path: str
    method: str
    manager: type
    method_name: str
    spec: CustomRouteSpec
    binding: Any

    @property
    def key(self) -> str:
        """``Manager.method``: how a probe or a pending reason names it."""
        return f"{self.manager.__name__}.{self.method_name}"

    @property
    def name(self) -> str:
        return f"{self.method} {self.path} ({self.key})"


def iter_custom_routes(app: Any) -> List[CustomRoute]:
    """Every custom route ``app`` mounts in its schema, read from the
    handler ``register_custom_routes`` built for it."""
    from fastapi.routing import iter_route_contexts

    found: List[CustomRoute] = []
    for context in iter_route_contexts(app.routes):
        route = context.original_route
        endpoint = getattr(route, "endpoint", None)
        if endpoint is None or getattr(endpoint, "__qualname__", "") != (
            _ENDPOINT_QUALNAME
        ):
            continue
        if not getattr(route, "include_in_schema", True):
            continue
        captured = inspect.getclosurevars(endpoint).nonlocals
        for method in sorted(getattr(route, "methods", None) or ()):
            found.append(
                CustomRoute(
                    path=str(context.path_format),
                    method=method,
                    manager=captured["manager_cls"],
                    method_name=captured["method_name"],
                    spec=captured["spec"],
                    binding=captured["binding"],
                )
            )
    return found


@dataclass
class ProbeContext:
    """What a probe gets: the test client, a prober of its own (``user``,
    with ``jwt`` and ``id``), the prober's team, a record of the class under
    test the prober created, and headers that sign the prober in."""

    server: Any
    user: Any
    team: Any
    entity: Any
    headers: Dict[str, str]
    extra: Dict[str, Any] = field(default_factory=dict)


# A probe calls its route once and returns the response.
QueryProbe = Callable[[ProbeContext], Any]


@dataclass
class ProbeWork:
    """The database work of one probe call."""

    statements: int
    rows: int
    rows_by_table: Dict[str, int]
    shapes: Dict[str, int]

    @classmethod
    def of(cls, reports: Iterable[QueryReport]) -> "ProbeWork":
        statements = rows = 0
        by_table: Dict[str, int] = {}
        shapes: Dict[str, int] = {}
        for report in reports:
            statements += report.statements
            rows += report.rows
            for table, count in report.rows_by_table.items():
                by_table[table] = by_table.get(table, 0) + count
            for shape, count in report.selects.items():
                shapes[shape] = shapes.get(shape, 0) + count
        return cls(statements, rows, by_table, shapes)


def measure(probe: QueryProbe, context: ProbeContext, route: CustomRoute) -> ProbeWork:
    """Call ``probe`` twice (the first warms caches) and return the second
    call's work. A probe whose call is refused (4xx/5xx) measured nothing,
    and fails here."""
    probe(context)
    with collect_reports() as reports:
        response = probe(context)
    status = getattr(response, "status_code", None)
    assert status is not None and status < 400, (
        f"{route.name}: the probe's call answered {status}, so it measured "
        f"nothing: {getattr(response, 'text', '')[:300]}"
    )
    assert reports, (
        f"{route.name}: the probe's call closed no query scope; is "
        f"QUERY_BUDGET_MODE off?"
    )
    return ProbeWork.of(reports)


def growth(before: ProbeWork, after: ProbeWork, copies: int) -> List[str]:
    """How the work grew with ``copies`` copies of the world, as sentences:
    empty when it grew by less than one statement and one row per copy."""
    found: List[str] = []
    if after.rows - before.rows >= copies:
        tables = sorted(
            (
                (
                    table,
                    after.rows_by_table.get(table, 0)
                    - before.rows_by_table.get(table, 0),
                )
                for table in set(after.rows_by_table) | set(before.rows_by_table)
            ),
            key=lambda item: -item[1],
        )
        grown = ", ".join(f"{t} +{d}" for t, d in tables if d > 0)
        found.append(
            f"rows read grew {before.rows} -> {after.rows} with {copies} copies "
            f"of unrelated data ({grown}): it reads rows it does not use"
        )
    if after.statements - before.statements >= copies:
        shapes = sorted(
            (
                (shape, after.shapes.get(shape, 0) - before.shapes.get(shape, 0))
                for shape in after.shapes
            ),
            key=lambda item: -item[1],
        )
        worst = "; ".join(f"+{d}: {s[:200]}" for s, d in shapes[:3] if d > 0)
        found.append(
            f"statements grew {before.statements} -> {after.statements} with "
            f"{copies} copies of unrelated data: a query per unrelated row ({worst})"
        )
    return found


@contextmanager
def grown_world(engine: Any, tables: List[Any]) -> Iterator[Any]:
    """``tables`` grown by PROBE_COPIES copies of themselves, taken out again
    at the end for the tests that share the database."""
    from zephyrex.testing.WorldCopy import copy_world, remove_world

    copied = copy_world(engine, tables, PROBE_COPIES)
    assert copied.copied, (
        f"Copying {[t.name for t in tables]} added nothing "
        f"(skipped: {copied.skipped}); the probes would measure nothing"
    )
    try:
        yield copied
    finally:
        remove_world(engine, tables, copied)


def assert_probes_flat(
    routes: Iterable[CustomRoute],
    probes: Mapping[str, QueryProbe],
    context: ProbeContext,
    engine: Any,
    tables: List[Any],
) -> None:
    """Measure each of ``routes``' probes, grow ``tables`` by PROBE_COPIES
    copies of themselves, measure again, and fail on any route whose work
    grew: the check every probe runs, whatever test class declares it. The
    copies are taken out again, for the tests that share the database."""
    probed = [route for route in routes if route.key in probes]
    assert probed, "no route has a probe here; the check would measure nothing"
    before = {route.key: measure(probes[route.key], context, route) for route in probed}
    failures = []
    with grown_world(engine, tables) as copied:
        for route in probed:
            after = measure(probes[route.key], context, route)
            failures += [
                f"{route.name}: {problem}"
                for problem in growth(before[route.key], after, PROBE_COPIES)
            ]
    assert not failures, (
        "\n".join(failures) + f"\n(copied: {copied.copied}; "
        f"not copied: {copied.skipped})"
    )


def unprobed(
    routes: Iterable[CustomRoute],
    probes: Dict[str, QueryProbe],
    pending: Dict[str, str],
) -> List[str]:
    """Routes with neither a probe nor a pending reason, and pending reasons
    for routes that now have a probe or are gone, as sentences."""
    keys = {route.key for route in routes}
    problems = [
        f"{key} has no query probe (query_probes) and no reason it has none "
        f"(query_probes_pending)"
        for key in sorted(keys - set(probes) - set(pending))
    ]
    problems += [
        f"{key} is pending but has a probe: drop it from query_probes_pending"
        for key in sorted(set(pending) & set(probes))
    ]
    problems += [
        f"{key} is in query_probes or query_probes_pending but is no custom "
        f"route of this class"
        for key in sorted((set(probes) | set(pending)) - keys)
    ]
    return problems


def routes_of(app: Any, model: Optional[type]) -> List[CustomRoute]:
    """The custom routes whose manager serves ``model``."""
    return [
        route
        for route in iter_custom_routes(app)
        if getattr(route.manager, "Model", None) is model
    ]


@lru_cache(maxsize=1)
def framework_pending() -> FrozenSet[str]:
    """The framework's own custom routes that have no probe yet
    (``query_probes_pending.json``, a list that only shrinks)."""
    path = Path(__file__).with_name("query_probes_pending.json")
    return frozenset(json.loads(path.read_text())["pending"])


def pending_for(
    routes: Iterable[CustomRoute], declared: Dict[str, str]
) -> Dict[str, str]:
    """The class's own pending reasons, plus the framework's list for the
    framework managers among ``routes``."""
    pending = dict(declared)
    for route in routes:
        if route.manager.__module__.startswith("zephyrex.") and (
            route.key in framework_pending()
        ):
            pending.setdefault(route.key, "framework route not yet probed")
    return pending


def extension_of(model: type) -> Optional[str]:
    """The extension that defines ``model`` (``zephyrex.extensions.<name>``
    or an app's ``extensions.<name>``), or None for a core model."""
    parts = (model.__module__ or "").split(".")
    if len(parts) >= 3 and parts[:2] == ["zephyrex", "extensions"]:
        return parts[2]
    if len(parts) >= 2 and parts[0] == "extensions":
        return parts[1]
    return None
