# SPDX-License-Identifier: AGPL-3.0-or-later
"""The harness names nothing it does not define or import.

7d1f8678 dropped ``env`` from fixtures.py's imports while the team_p and
team_c fixtures still called it: a NameError only when a test first asked
for one. mypy did not see it (it does not check the bodies of untyped
functions, and most fixtures are untyped), so ruff's undefined-name rules
(pyflakes F821-F823) read the harness instead.
"""

import subprocess
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SRC = _REPO_ROOT / "src"

HARNESS = [
    *sorted(_SRC.glob("conftest*.py")),
    _SRC / "zephyrex" / "testing",
    _SRC / "zephyrex" / "AbstractTest.py",
    *sorted((_SRC / "zephyrex").glob("*/Abstract*Test.py")),
    *sorted((_SRC / "zephyrex").rglob("conftest.py")),
]
UNDEFINED_NAMES = "F821,F822,F823"


def ruff(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "ruff", "check", "--no-cache", "--isolated", *args],
        capture_output=True,
        text=True,
        timeout=120,
    )


def test_ruff_reports_an_undefined_name(tmp_path: Path) -> None:
    probe = tmp_path / "probe.py"
    probe.write_text("def fixture():\n    return env('SYSTEM_ID')\n")
    done = ruff("--select", UNDEFINED_NAMES, str(probe))
    assert done.returncode == 1, done.stdout + done.stderr
    assert "F821" in done.stdout and "`env`" in done.stdout, done.stdout


def test_the_harness_names_nothing_undefined() -> None:
    paths = [str(path) for path in HARNESS if path.exists()]
    assert len(paths) > 10, paths
    done = ruff("--select", UNDEFINED_NAMES, *paths)
    assert done.returncode == 0, done.stdout + done.stderr
