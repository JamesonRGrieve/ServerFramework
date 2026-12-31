# SPDX-License-Identifier: AGPL-3.0-or-later
"""A run fails, by name, when a collected test has no result.

pytest and xdist only report what ran. A scheduler that loses a test loses it
silently: nine speed tests were dropped from every full run for four months,
and the run was green each time. This plugin compares what was collected with
what reported, and fails the run for the difference.

A run that was told to stop early (``-x``, ``--maxfail``, Ctrl-C, a usage or
internal error) has already failed and says why; it is left alone, and so is
one that only collects.
"""

from typing import Any, List, Optional, Set

import pytest

_NAMES_SHOWN = 50


class _Results:
    """The nodeids that reported, and those found missing, in this process."""

    reported: Set[str] = set()
    missing: List[str] = []


def _collected(session: Any) -> Optional[List[str]]:
    """What the run set out to test; None where that can't be told."""
    distributed = session.config.pluginmanager.get_plugin("dsession")
    if distributed is None:
        return [item.nodeid for item in session.items]
    if getattr(distributed, "shouldstop", False):
        return None
    collection = getattr(getattr(distributed, "sched", None), "collection", None)
    return None if collection is None else list(collection)


def without_result(collected: List[str], reported: Set[str]) -> List[str]:
    """The collected tests that never reported, in collection order."""
    return [nodeid for nodeid in collected if nodeid not in reported]


def pytest_sessionstart(session: pytest.Session) -> None:
    _Results.reported = set()
    _Results.missing = []


def pytest_runtest_logreport(report: pytest.TestReport) -> None:
    if report.when == "call" or not report.passed:
        _Results.reported.add(report.nodeid)


def pytest_sessionfinish(session: Any, exitstatus: int) -> None:
    config = session.config
    if hasattr(config, "workerinput"):  # the controller checks for them all
        return
    if exitstatus not in (pytest.ExitCode.OK, pytest.ExitCode.TESTS_FAILED):
        return
    if session.shouldstop or session.shouldfail:
        return
    if any(
        config.getoption(option, False)
        for option in ("collectonly", "setuponly", "setupplan")
    ):
        return
    collected = _collected(session)
    if collected is None:
        return
    _Results.missing = without_result(collected, _Results.reported)
    if _Results.missing:
        session.exitstatus = pytest.ExitCode.TESTS_FAILED


def pytest_terminal_summary(terminalreporter: Any) -> None:
    missing = _Results.missing
    if not missing:
        return
    terminalreporter.write_sep("=", "collected tests without a result", red=True)
    terminalreporter.write_line(
        f"{len(missing)} collected tests never reported, so this run fails:"
    )
    for nodeid in missing[:_NAMES_SHOWN]:
        terminalreporter.write_line(f"NO RESULT {nodeid}")
    if len(missing) > _NAMES_SHOWN:
        terminalreporter.write_line(f"... and {len(missing) - _NAMES_SHOWN} more")
