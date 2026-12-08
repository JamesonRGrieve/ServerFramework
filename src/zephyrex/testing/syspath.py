# SPDX-License-Identifier: AGPL-3.0-or-later
"""Who changed ``sys.path`` and did not put it back.

Every framework import is rooted at ``zephyrex.``. A test that leaves the
package directory (``src/zephyrex``) on ``sys.path`` makes ``lib``,
``extensions`` and ``database`` importable as top-level packages for every
later test on its xdist worker, so a module can load twice under two names,
and Migration_paths_test, which guards exactly that, fails far from the
cause (ff0eec13: registry_test's import-time append). The harness checks
``sys.path`` around each module's import (its first test fails), each
module's fixtures and each test, puts it back, and fails the one that
changed it.

On by default. A suite that edits ``sys.path`` on purpose turns it off
with the ini option ``zephyrex_syspath_guard = false`` or the environment
variable ``ZEPHYREX_SYSPATH_GUARD=0``.
"""

import os
import sys
from contextlib import contextmanager
from typing import Iterator, List, Optional

import pytest

# The attribute a test module's collector carries when importing it changed
# ``sys.path``: what changed, until its first test fails for it.
IMPORT_CHANGE = "_zephyrex_sys_path_change"

INI = "zephyrex_syspath_guard"
ENV = "ZEPHYREX_SYSPATH_GUARD"
_OFF = ("0", "false", "no", "off")


def enabled(config: pytest.Config) -> bool:
    """Whether the guard runs: the environment variable, when set, wins over
    the ini option; on unless one says otherwise."""
    value = os.environ.get(ENV)
    if value is not None:
        return value.strip().lower() not in _OFF
    try:
        return bool(config.getini(INI))
    except ValueError:  # the option was never registered
        return True


def change(before: List[str], after: List[str]) -> Optional[str]:
    """How ``after`` differs from ``before``, or None when it does not."""
    if before == after:
        return None
    added = [entry for entry in after if entry not in before]
    removed = [entry for entry in before if entry not in after]
    if not added and not removed:
        return "reordered sys.path"
    parts = []
    if added:
        parts.append(f"added {added}")
    if removed:
        parts.append(f"removed {removed}")
    return " and ".join(parts) + " on sys.path"


def describe(what: str, changed: str) -> str:
    return (
        f"{what} {changed} and did not put it back (restored now). Undo it "
        "where it is made: monkeypatch.syspath_prepend, or a try/finally that "
        "restores the list; framework imports need no path entry."
    )


@contextmanager
def kept(what: str) -> Iterator[None]:
    """Fail when ``sys.path`` differs on leaving from on entering, after
    putting the entering list back, so the next test starts clean."""
    before = list(sys.path)
    try:
        yield
    finally:
        changed = change(before, sys.path)
        sys.path[:] = before
    if changed:
        pytest.fail(describe(what, changed), pytrace=False)
