# SPDX-License-Identifier: AGPL-3.0-or-later
"""Query scaling probes for abilities: the twin of
:mod:`zephyrex.testing.QueryProbes`, which covers custom routes.

An ability that acts for a user must do the same database work however much
unrelated data the database holds. A probe calls one ability; the
extension's data is grown with copies of itself, and the probe calls it
again. An ability that lists all its user has is probed as a user with none:
the copies belong to the same people, so anyone else's list grows rightly.

Every ability that takes a ``requester_id`` has a probe, named
``"extension.ability"`` in a test, or is in ``ability_probes_pending.json``.
"""

from __future__ import annotations

import inspect
import json
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Dict, FrozenSet, List, Mapping

from zephyrex.extensions.AbstractExtensionProvider import _marked, takes_requester
from zephyrex.lib.QueryBudget import collect_reports, query_scope
from zephyrex.testing.QueryProbes import PROBE_COPIES, ProbeWork, growth, grown_world

# Calls its ability once; what it returns is awaited if it can be.
AbilityProbe = Callable[[], Any]


def user_abilities(model_registry: Any) -> Dict[str, Callable[..., Any]]:
    """The abilities of the loaded extensions that act for a user, by
    ``extension.ability``."""
    registry = getattr(model_registry, "extension_registry", None)
    found: Dict[str, Callable[..., Any]] = {}
    for extension in getattr(registry, "extensions", None) or []:
        for attribute, info in _marked(extension, "_ability_info"):
            method = getattr(extension, attribute)
            if takes_requester(method):
                found[f"{extension.name}.{info['name']}"] = method
    return found


@lru_cache(maxsize=1)
def abilities_pending() -> FrozenSet[str]:
    """The framework's own abilities that have no probe yet (a list that only
    shrinks)."""
    path = Path(__file__).with_name("ability_probes_pending.json")
    return frozenset(json.loads(path.read_text())["pending"])


async def measure_ability(name: str, probe: AbilityProbe) -> ProbeWork:
    """Call ``probe`` twice (the first warms caches) and return the second
    call's work. A probe that raises measured nothing: it fails the test."""
    for _ in range(2):
        with collect_reports() as reports:
            with query_scope(name, mode="log"):
                answer = probe()
                if inspect.isawaitable(answer):
                    await answer
    work = ProbeWork.of(reports)
    assert work.statements, f"{name}: the probe ran no statement; it measured nothing"
    return work


async def assert_abilities_flat(
    probes: Mapping[str, AbilityProbe], engine: Any, tables: List[Any]
) -> None:
    """Measure each probe, grow ``tables`` by PROBE_COPIES copies of
    themselves, measure again, and fail on any ability whose work grew."""
    assert probes, "no ability has a probe here; the check would measure nothing"
    before = {name: await measure_ability(name, probes[name]) for name in probes}
    failures = []
    with grown_world(engine, tables) as copied:
        for name, probe in probes.items():
            after = await measure_ability(name, probe)
            failures += [
                f"{name}: {problem}"
                for problem in growth(before[name], after, PROBE_COPIES)
            ]
    assert not failures, "\n".join(failures) + (
        f"\n(copied: {copied.copied}; not copied: {copied.skipped})"
    )
