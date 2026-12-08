# SPDX-License-Identifier: AGPL-3.0-or-later
"""Tests that cannot run here say why, and the run counts them.

A test that needs a command-line tool the host lacks (``sqlite3``,
``xmlsec1``, ``ldapsearch``) used to fail or error on that host, which read as
a broken test; a test that needs live credentials the host lacks used to run
anyway against the real service with an empty key, as an ``xfail`` that
showed nothing either way. Both are now skips with a reason in a fixed form,
and the terminal summary counts them by tool and by provider, so coverage a
host cannot give stays visible instead of silent.
"""

import re
import shutil
from typing import Dict, Iterable

import pytest

# The reason prefixes the summary counts by.
MISSING_TOOL = "missing tool"
NO_CREDENTIALS = "live: credentials not set"

_COUNTED = re.compile(
    rf"^(?:Skipped: )?(?P<kind>{re.escape(MISSING_TOOL)}|{re.escape(NO_CREDENTIALS)})"
    r": (?P<name>[^\s(]+)"
)


def missing_tool_reason(name: str, why: str) -> str:
    return f"{MISSING_TOOL}: {name} ({why})"


def no_credentials_reason(provider: str, detail: str) -> str:
    return f"{NO_CREDENTIALS}: {provider} ({detail})"


def requires_tool(name: str, why: str) -> pytest.MarkDecorator:
    """Skip a test, class or module (``pytestmark``) when ``name`` is not
    on PATH."""
    return pytest.mark.skipif(
        shutil.which(name) is None, reason=missing_tool_reason(name, why)
    )


def tool_path(name: str, why: str) -> str:
    """The path of ``name``, for a fixture or helper that runs it; skips
    the test that asked when the host lacks it."""
    path = shutil.which(name)
    if path is None:
        pytest.skip(missing_tool_reason(name, why))
    return path


def counted_skips(reasons: Iterable[str]) -> Dict[str, Dict[str, int]]:
    """Skip reasons grouped as ``{prefix: {tool or provider: count}}``; any
    other skip is not counted."""
    counts: Dict[str, Dict[str, int]] = {MISSING_TOOL: {}, NO_CREDENTIALS: {}}
    for reason in reasons:
        match = _COUNTED.match(reason)
        if match:
            names = counts[match["kind"]]
            names[match["name"]] = names.get(match["name"], 0) + 1
    return counts


def summary_line(counts: Dict[str, Dict[str, int]]) -> str:
    """One line, printed even when both counts are empty, so a gate can
    always find it."""

    def listed(names: Dict[str, int]) -> str:
        return ", ".join(f"{n}={c}" for n, c in sorted(names.items())) or "none"

    return (
        f"skipped for {MISSING_TOOL}: {listed(counts[MISSING_TOOL])}; "
        f"skipped {NO_CREDENTIALS}: {listed(counts[NO_CREDENTIALS])}"
    )


def skip_reason(report: object) -> str:
    """A skipped report's reason (pytest keeps it as ``(path, line,
    reason)``), or "" when it has none."""
    longrepr = getattr(report, "longrepr", None)
    if isinstance(longrepr, tuple) and len(longrepr) == 3:
        return str(longrepr[2])
    return ""
