# SPDX-License-Identifier: AGPL-3.0-or-later
"""The collector runs once memory grew by the step, and not otherwise."""

from typing import Any, List, Optional

import pytest

from zephyrex.testing import collection


@pytest.fixture
def ran(monkeypatch: pytest.MonkeyPatch) -> List[int]:
    """One entry per collection, on a worker that has not collected yet."""
    calls: List[int] = []
    monkeypatch.setattr(collection.gc, "collect", lambda: calls.append(1))
    monkeypatch.setattr(collection, "_settled_mb", None)
    return calls


def _at(monkeypatch: Any, *readings: Optional[int]) -> None:
    left = list(readings)
    monkeypatch.setattr(collection, "resident_mb", lambda: left.pop(0))


def test_it_collects_once_memory_grew_by_the_step(ran, monkeypatch) -> None:
    # First call: before and after. Then one reading a call, two when it runs.
    _at(monkeypatch, 500, 400, 463, 464, 410, 473)
    done = [collection.collect_if_grown() for _ in range(4)]
    assert done == [True, False, True, False]
    assert len(ran) == 2


def test_growth_is_counted_from_the_least_seen(ran, monkeypatch) -> None:
    _at(monkeypatch, 500, 500, 420, 484, 420)
    done = [collection.collect_if_grown() for _ in range(3)]
    assert done == [True, False, True]


def test_a_wider_step_waits_for_more(ran, monkeypatch) -> None:
    _at(monkeypatch, 500, 400, 911, 912, 450)
    done = [collection.collect_if_grown(512) for _ in range(3)]
    assert done == [True, False, True]


def test_where_memory_cannot_be_told_it_always_collects(ran, monkeypatch) -> None:
    _at(monkeypatch, None, None, None, None)
    assert collection.collect_if_grown() and collection.collect_if_grown()


def test_memory_is_read_here() -> None:
    held = collection.resident_mb()
    assert held is None or held > 0
