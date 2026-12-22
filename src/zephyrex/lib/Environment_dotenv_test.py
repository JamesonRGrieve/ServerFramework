# SPDX-License-Identifier: AGPL-3.0-or-later
"""Which .env importing zephyrex loads (2026-12-04, B7). A bare
``load_dotenv()`` searched upward from the *package's* directory, not the
working directory: a consumer's .env was found only when its venv sat
inside the project, and a .env in any ancestor of the package directory
(``/opt/.env``, ``/.env``) was loaded into every process. It is now the
working directory's .env (or its nearest ancestor's), and the process
environment always wins over it."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Dict, Optional

import pytest

import zephyrex

NAME = "ZX_DOTENV_TEST_VALUE"
_IMPORT_TIMEOUT_SECONDS = 300
# The per-test hang guard (300 s) must sit above the probe's own limit,
# or a probe slowed by a loaded runner is failed as a hang before its
# timeout can speak (zxs-full-17).
pytestmark = pytest.mark.timeout(_IMPORT_TIMEOUT_SECONDS + 60)
PACKAGE_DIR = Path(zephyrex.__file__).resolve().parent


def _imported_value(
    cwd: Path, package_parent: Path, extra: Optional[Dict[str, str]] = None
) -> str:
    environ = {
        k: v for k, v in os.environ.items() if k != NAME and not k.startswith("PYTEST_")
    }
    environ["PYTHONPATH"] = str(package_parent)
    environ.update(extra or {})
    # A script file, as a real process runs: under ``python -c`` python-dotenv
    # treats the process as interactive and searches from the working
    # directory whatever the code asks, which hides the bug.
    script = cwd / "zx_dotenv_probe.py"
    script.write_text(
        "import os, zephyrex.lib.Environment\n"
        f"print(os.environ.get({NAME!r}, '<unset>'))\n"
    )
    try:
        result = subprocess.run(
            [sys.executable, str(script)],
            cwd=cwd,
            env=environ,
            capture_output=True,
            text=True,
            timeout=_IMPORT_TIMEOUT_SECONDS,
        )
    finally:
        script.unlink()
    assert result.returncode == 0, result.stderr[-2000:]
    return result.stdout.strip().splitlines()[-1]


def _package_under(root: Path) -> Path:
    """A directory whose ``zephyrex`` is this source tree (a symlink), so
    the package's directory has ``root`` as an ancestor."""
    root.mkdir(parents=True, exist_ok=True)
    (root / "zephyrex").symlink_to(PACKAGE_DIR, target_is_directory=True)
    return root


def test_the_working_directorys_env_is_loaded(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    (project / ".env").write_text(f"{NAME}=from-cwd\n")
    assert _imported_value(project, PACKAGE_DIR.parent) == "from-cwd"


def test_an_ancestor_of_the_working_directory_is_searched(tmp_path):
    project = tmp_path / "project"
    (project / "sub").mkdir(parents=True)
    (project / ".env").write_text(f"{NAME}=from-project\n")
    assert _imported_value(project / "sub", PACKAGE_DIR.parent) == "from-project"


def test_a_env_above_the_package_is_not_loaded(tmp_path):
    installed = _package_under(tmp_path / "opt" / "site")
    (tmp_path / "opt" / ".env").write_text(f"{NAME}=from-above-the-package\n")
    (installed / ".env").write_text(f"{NAME}=from-beside-the-package\n")
    elsewhere = tmp_path / "work"
    elsewhere.mkdir()
    assert _imported_value(elsewhere, installed) == "<unset>"


def test_the_process_environment_wins(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    (project / ".env").write_text(f"{NAME}=from-file\n")
    value = _imported_value(project, PACKAGE_DIR.parent, {NAME: "from-process"})
    assert value == "from-process"
