# SPDX-License-Identifier: AGPL-3.0-or-later
"""A conftest's fixtures reach every test under it, whatever the arguments.

pytest 9.1 bound a conftest's fixtures to the first Directory node collected
for its folder. Arguments that walk the same folder more than once (a file
from an ancestor folder between two from under it) built a second node, and
tests under that one lost every conftest fixture: "fixture 'provider_instance'
not found" for EXT_Database_test in a mixed run, while it passed alone
(pytest-dev/pytest#14964, fixed in 9.2.0 by #14645).

The tree mirrors the repo's: a package root (``src``), a plain folder with a
conftest (``extensions``) and a folder beneath it (``database``).
"""

import os
import subprocess
import sys
import textwrap
from pathlib import Path
from typing import List

import pytest

TOP = "src/top_test.py"
SIBLING = "src/extensions/sibling_test.py"
LEAF = "src/extensions/database/leaf_test.py"

FILES = {
    "pytest.ini": "[pytest]\npython_files = *_test.py\n",
    "src/__init__.py": "",
    TOP: "def test_top():\n    pass\n",
    "src/extensions/conftest.py": textwrap.dedent("""\
        import pytest


        @pytest.fixture
        def provided():
            return "from the extensions conftest"
        """),
    SIBLING: "def test_sibling(provided):\n    assert provided\n",
    LEAF: "def test_leaf(provided):\n    assert provided\n",
}


def run_pytest(root: Path, args: List[str]) -> subprocess.CompletedProcess:
    # Only pytest itself: the suite's plugins (xdist, asyncio, order) are
    # not what is under test, and loading them costs seconds per run.
    env = {**os.environ, "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"}
    env.pop("PYTEST_ADDOPTS", None)
    env.pop("PYTEST_XDIST_WORKER", None)
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "no:cacheprovider",
            "--import-mode=importlib",
            "-q",
            *args,
        ],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    for name, text in FILES.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    return tmp_path


@pytest.mark.parametrize(
    "args",
    [
        [LEAF],
        [TOP, SIBLING, LEAF],
        # The shape of the failing mix: an ancestor's file between files
        # from under the conftest, then the deeper folder.
        [SIBLING, TOP, LEAF],
        [LEAF, TOP, LEAF],
    ],
    ids=["leaf-alone", "top-sibling-leaf", "sibling-top-leaf", "leaf-top-leaf"],
)
def test_conftest_fixtures_reach_every_test(tree: Path, args: List[str]) -> None:
    done = run_pytest(tree, args)
    assert "not found" not in done.stdout, done.stdout
    assert done.returncode == 0, done.stdout + done.stderr
