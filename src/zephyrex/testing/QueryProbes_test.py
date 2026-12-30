# SPDX-License-Identifier: AGPL-3.0-or-later
"""testing.QueryProbes: growth with unrelated data is caught, flat work
passes, every route is probed or pending, and the framework's pending list
names only routes that exist."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict

import pytest

from zephyrex.lib.QueryBudget import QueryReport
from zephyrex.testing.AbilityProbes import (
    abilities_pending,
    measure_ability,
    user_abilities,
)
from zephyrex.testing.QueryProbes import (
    ProbeWork,
    extension_of,
    framework_pending,
    growth,
    iter_custom_routes,
    unprobed,
)


def _work(statements: int, rows: Dict[str, int], shapes: Dict[str, int]) -> ProbeWork:
    report = QueryReport(label="probe")
    report.statements = statements
    for table, count in rows.items():
        report.record_read(table, count)
    for shape, count in shapes.items():
        report.selects[shape] = count
    return ProbeWork.of([report])


def test_a_whole_table_read_grows_with_the_copies() -> None:
    """rpg-ai's first shape: traits of the whole system read per roll."""
    before = _work(3, {"traits": 40}, {"SELECT traits": 1})
    after = _work(3, {"traits": 280}, {"SELECT traits": 1})
    found = growth(before, after, 6)
    assert len(found) == 1
    assert "rows read grew 40 -> 280" in found[0] and "traits +240" in found[0]


def test_a_query_per_unrelated_row_grows_with_the_copies() -> None:
    before = _work(4, {}, {"SELECT person_traits WHERE id = ?": 2})
    after = _work(16, {}, {"SELECT person_traits WHERE id = ?": 14})
    found = growth(before, after, 6)
    assert len(found) == 1 and "statements grew 4 -> 16" in found[0]
    assert "+12: SELECT person_traits" in found[0]


def test_flat_work_passes() -> None:
    before = _work(5, {"traits": 3}, {"SELECT traits": 1})
    after = _work(5, {"traits": 3}, {"SELECT traits": 1})
    assert growth(before, after, 6) == []


class _Route:
    def __init__(self, key: str) -> None:
        self.key = key


def test_every_route_needs_a_probe_or_a_reason() -> None:
    routes = [_Route("Rolls.roll"), _Route("Rolls.history"), _Route("Rolls.undo")]
    problems = unprobed(
        routes,  # type: ignore[arg-type]
        {"Rolls.roll": lambda c: c, "Rolls.gone": lambda c: c},
        {"Rolls.history": "streams", "Rolls.roll": "old"},
    )
    assert problems == [
        "Rolls.undo has no query probe (query_probes) and no reason it has "
        "none (query_probes_pending)",
        "Rolls.roll is pending but has a probe: drop it from query_probes_pending",
        "Rolls.gone is in query_probes or query_probes_pending but is no custom "
        "route of this class",
    ]


def test_extension_of_reads_framework_and_app_modules() -> None:
    framework = type("M", (), {"__module__": "zephyrex.extensions.rooms.BLL_Rooms"})
    app = type("M", (), {"__module__": "extensions.rpg_dice.BLL_Dice"})
    core = type("M", (), {"__module__": "zephyrex.logic.BLL_Auth.team"})
    assert extension_of(framework) == "rooms"
    assert extension_of(app) == "rpg_dice"
    assert extension_of(core) is None


@pytest.fixture(scope="module")
def app(request: Any, tmp_path_factory: Any) -> Any:
    """An app with every in-framework extension."""
    from zephyrex.testing.apps import build_every_extension

    return build_every_extension(request, tmp_path_factory, "query_probes")


def test_framework_pending_names_only_mounted_routes(app: Any) -> None:
    """A stale entry hides nothing, but it lets the list stop shrinking
    unnoticed: each one must be a custom route an app mounts."""
    keys = {route.key for route in iter_custom_routes(app)}
    assert len(keys) > 100, "the walk reached too few custom routes"
    stale = sorted(framework_pending() - keys)
    assert not stale, f"query_probes_pending.json names no mounted route: {stale}"


def test_every_mounted_framework_route_is_pending_or_probed(app: Any) -> None:
    """A framework custom route added without a probe fails here, wherever
    its EP test is, or if it has none (the per-class coverage test only sees
    routes whose model has an EP test). A probe is found by its key, quoted
    in a test file's ``query_probes``; read from the sources, so it holds on
    every worker whatever modules that worker imported."""
    import zephyrex

    root = Path(zephyrex.__file__).parent
    tests = "\n".join(p.read_text() for p in root.rglob("*_test.py"))
    missing = sorted(
        route.name
        for route in iter_custom_routes(app)
        if route.manager.__module__.startswith("zephyrex.")
        and route.key not in framework_pending()
        and f'"{route.key}"' not in tests
    )
    assert not missing, f"Custom routes with no query probe: {missing}"


def test_pending_abilities_are_all_loaded(app: Any) -> None:
    keys = set(user_abilities(app.state.model_registry))
    assert len(keys) > 100, "the walk reached too few abilities"
    stale = sorted(abilities_pending() - keys)
    assert not stale, f"ability_probes_pending.json names no ability: {stale}"


def test_every_ability_that_acts_for_a_user_is_pending_or_probed(app: Any) -> None:
    """As for routes: a probe is found by its name, quoted in a test file."""
    import zephyrex

    root = Path(zephyrex.__file__).parent
    tests = "\n".join(p.read_text() for p in root.rglob("*_test.py"))
    keys = {
        name
        for name, method in user_abilities(app.state.model_registry).items()
        if method.__module__.startswith("zephyrex.")
    }
    probed = {name for name in keys if f'"{name}": lambda' in tests}
    missing = sorted(keys - probed - abilities_pending())
    assert not missing, f"Abilities with no query probe: {missing}"
    both = sorted(probed & abilities_pending())
    assert not both, f"Drop these from ability_probes_pending.json: {both}"


async def test_an_ability_probe_that_runs_no_statement_fails() -> None:
    with pytest.raises(AssertionError, match="ran no statement"):
        await measure_ability("rolls.roll", lambda: None)
