# SPDX-License-Identifier: AGPL-3.0-or-later
"""testing.QueryLint: rpg-ai's three shapes (2026-12-10) are found, their
fixed forms are not, a reason on the line silences one, and the framework's
own count of findings only goes down."""

from __future__ import annotations

import json
import textwrap
from collections import Counter
from pathlib import Path
from typing import Dict, List

from zephyrex.testing.QueryLint import lint_paths, lint_source, source_files


def _rules(source: str) -> List[str]:
    return [f.rule for f in lint_source(textwrap.dedent(source), "m.py")]


def test_a_whole_table_list_is_found() -> None:
    """rpg-ai: ItemInstanceManager.list() then filtered by location."""
    assert _rules("items = ItemInstanceManager.list()\n") == ["whole-table"]


def test_a_list_with_criteria_is_not_whole_table() -> None:
    assert _rules("items = ItemInstanceManager.list(location_id=here)\n") == []


def test_a_comprehension_filtering_rows_by_attribute_is_found() -> None:
    """rpg-ai: [t for t in TraitManager.list(...) if stat_name(t.name) == name]."""
    found = _rules("""
        traits = [
            t for t in TraitManager.list(game_system_id=system)
            if stat_name(t.name) == name
        ]
        """)
    assert found == ["python-filter"]


def test_a_comprehension_filtering_by_something_else_is_not() -> None:
    assert (
        _rules("names = [t.name for t in Traits.list(system_id=s) if allowed]\n") == []
    )


def test_a_loop_keeping_rows_by_attribute_is_found() -> None:
    found = _rules("""
        for item in Items.list(owner_id=me):
            if item.location_id == here:
                keep.append(item)
        """)
    assert found == ["python-filter"]


def test_a_loop_that_continues_past_rows_is_found() -> None:
    found = _rules("""
        for item in Items.list(owner_id=me):
            if item.location_id != here:
                continue
            keep.append(item)
        """)
    assert found == ["python-filter"]


def test_a_list_per_loop_item_is_found() -> None:
    """rpg-ai: PersonTraitManager.list(person_id=p, trait_id=t) in a loop."""
    found = _rules("""
        for trait in traits:
            rows = PersonTraitManager.list(person_id=person, trait_id=trait.id)
        """)
    assert found == ["per-item"]


def test_one_read_for_all_items_is_not() -> None:
    found = _rules("""
        rows = PersonTraitManager.list(
            person_id=person, filters=[DB.trait_id.in_([t.id for t in traits])]
        )
        """)
    assert found == []


def test_a_reason_on_the_line_silences_a_finding() -> None:
    source = "ids = ServiceRegistry.list()  # query-lint: not a manager\n"
    assert _rules(source) == []


def test_a_reason_anywhere_in_a_multi_line_statement_counts() -> None:
    found = _rules("""
        traits = [  # query-lint: a dozen rows, cached per system
            t for t in TraitManager.list(game_system_id=system)
            if t.name == name
        ]
        """)
    assert found == []


def test_tests_and_migrations_are_not_read(tmp_path: Path) -> None:
    (tmp_path / "BLL_X.py").write_text("x = M.list()\n")
    (tmp_path / "BLL_X_test.py").write_text("x = M.list()\n")
    (tmp_path / "migrations").mkdir()
    (tmp_path / "migrations" / "001.py").write_text("x = M.list()\n")
    found = lint_paths(source_files(tmp_path), tmp_path)
    assert [f.path for f in found] == ["BLL_X.py"]


BASELINE = Path(__file__).with_name("query_lint_baseline.json")


def test_the_framework_has_no_more_findings_than_its_baseline() -> None:
    """A ratchet: a file's count of each rule never rises, and a baseline
    above the count must come down in the same change (fix one, lower it).
    A new finding is fixed or gets a reason on its line."""
    import zephyrex

    package = Path(zephyrex.__file__).parent
    found = lint_paths(source_files(package), package.parent)
    counts: Dict[str, Counter] = {}
    for finding in found:
        counts.setdefault(finding.path, Counter())[finding.rule] += 1
    baseline = json.loads(BASELINE.read_text())["counts"]
    assert len(found) > 0 or not baseline, "the check read nothing"
    risen = {
        (path, rule)
        for path, rules in counts.items()
        for rule, n in rules.items()
        if n > baseline.get(path, {}).get(rule, 0)
    }
    assert not risen, "Query lint findings rose:\n" + "\n".join(
        str(f) for f in found if (f.path, f.rule) in risen
    )
    fallen = [
        f"{path} {rule}: baseline {n}, now {counts.get(path, Counter())[rule]}"
        for path, rules in baseline.items()
        for rule, n in rules.items()
        if counts.get(path, Counter())[rule] < n
    ]
    assert not fallen, "Lower query_lint_baseline.json:\n" + "\n".join(fallen)
