# SPDX-License-Identifier: AGPL-3.0-or-later
"""The pre-commit gate tests what the commit holds, not what is on disk (#250).

Each test commits in a repository of its own through the real hook. Its
``.venv/bin/python`` runs the repository's ``suite`` and ``ratchet`` shell
files in place of pytest and the ratchet, in the directory the hook chose."""

import os
import subprocess
from pathlib import Path

import pytest

_HOOK = Path(__file__).resolve().parents[1] / ".githooks" / "pre-commit"
_BOUND_SECONDS = 60
_PYTHON = """#!/usr/bin/env bash
case "$*" in
  "-m pytest"*) bash ./suite ;;
  "scripts/ratchet-check.py") bash ./ratchet ;;
  *) echo "unexpected: $*"; exit 9 ;;
esac
"""
_BASELINE = ".ratchet-baseline.json"
_FLOORS = ".efficiency-baseline.local.json"


class _Repo:
    def __init__(self, root: Path):
        self.root = root
        self.scratch = root.parent / "scratch"
        self.scratch.mkdir()
        root.mkdir()
        self.git("init", "-q", "-b", "main")
        self.write(".gitignore", f".venv\n{_FLOORS}\n")
        self.write("suite", "true\n")
        self.write("ratchet", "true\n")
        self.write(_BASELINE, "1\n")
        python = root / ".venv" / "bin" / "python"
        python.parent.mkdir(parents=True)
        python.write_text(_PYTHON)
        python.chmod(0o755)
        self.git("add", ".")
        self.git("commit", "-q", "-m", "start")
        self.git("config", "core.hooksPath", str(_HOOK.parent))

    def run(self, *arguments: str) -> "subprocess.CompletedProcess[str]":
        environment = {
            name: value
            for name, value in os.environ.items()
            if not name.startswith("GIT_")
        }
        environment["TMPDIR"] = str(self.scratch)
        return subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *arguments],
            cwd=self.root,
            env=environment,
            capture_output=True,
            text=True,
            timeout=_BOUND_SECONDS,
        )

    def git(self, *arguments: str) -> str:
        done = self.run(*arguments)
        assert done.returncode == 0, done.stdout + done.stderr
        return done.stdout

    def write(self, name: str, text: str) -> None:
        (self.root / name).write_text(text)

    def read(self, name: str) -> str:
        return (self.root / name).read_text()

    def commit(self, *arguments: str) -> "subprocess.CompletedProcess[str]":
        return self.run("commit", "-q", "-m", "change", *arguments)


@pytest.fixture
def repo(tmp_path: Path) -> _Repo:
    return _Repo(tmp_path / "repo")


def test_a_staged_fault_fails_whatever_the_file_on_disk_says(repo):
    repo.write("suite", "exit 1\n")
    repo.git("add", "suite")
    repo.write("suite", "true\n")
    done = repo.commit()
    assert done.returncode != 0
    assert "tests did not pass" in done.stdout + done.stderr


def test_an_unstaged_fault_does_not_stop_the_commit_and_is_kept(repo):
    repo.write("suite", "true # reviewed\n")
    repo.git("add", "suite")
    repo.write("suite", "exit 1\n")
    done = repo.commit()
    assert done.returncode == 0, done.stdout + done.stderr
    assert repo.git("show", "HEAD:suite") == "true # reviewed\n"
    assert repo.read("suite") == "exit 1\n"


def test_a_commit_that_needs_an_untracked_file_fails(repo):
    repo.write("suite", "test -f helper\n")
    repo.git("add", "suite")
    repo.write("helper", "")
    assert repo.commit().returncode != 0
    repo.git("add", "helper")
    done = repo.commit()
    assert done.returncode == 0, done.stdout + done.stderr


def test_the_suite_imports_the_copy_and_sees_no_git_variables(repo):
    repo.write("suite", 'test "$PYTHONPATH" = "$PWD/src" && test -z "${GIT_DIR+x}"\n')
    repo.write("ratchet", 'test -z "${GIT_INDEX_FILE+x}"\n')
    repo.git("add", "suite", "ratchet")
    done = repo.commit()
    assert done.returncode == 0, done.stdout + done.stderr


@pytest.mark.parametrize("suite", ["true\n", "exit 1\n"], ids=["passed", "failed"])
def test_the_copy_is_removed(repo, suite):
    repo.write("suite", suite + "# changed\n")
    repo.git("add", "suite")
    repo.commit()
    assert list(repo.scratch.iterdir()) == []


def test_a_ratchet_failure_fails_the_commit(repo):
    repo.write("ratchet", "exit 1\n")
    repo.git("add", "ratchet")
    done = repo.commit()
    assert done.returncode != 0
    assert "ratchet regression" in done.stdout + done.stderr


def test_an_improved_baseline_is_in_the_commit(repo):
    repo.write("ratchet", f"echo 2 > {_BASELINE}\n")
    repo.git("add", "ratchet")
    done = repo.commit()
    assert done.returncode == 0, done.stdout + done.stderr
    assert repo.git("show", f"HEAD:{_BASELINE}") == "2\n"
    assert repo.git("status", "--short") == ""


def test_an_improved_baseline_does_not_overwrite_an_unstaged_edit(repo):
    repo.write("ratchet", f"echo 2 > {_BASELINE}\n")
    repo.git("add", "ratchet")
    repo.write(_BASELINE, "mine\n")
    assert repo.commit().returncode != 0
    assert repo.read(_BASELINE) == "mine\n"


def test_a_commit_of_named_paths_cannot_take_an_improved_baseline(repo):
    repo.write("ratchet", f"echo 2 > {_BASELINE}\n")
    done = repo.commit("--", "ratchet")
    assert done.returncode != 0
    assert "pathspec" in done.stdout + done.stderr
    # Left on disk, to stage as the message says.
    assert repo.read(_BASELINE) == "2\n"


def test_the_machines_speed_floors_go_in_and_come_back(repo):
    repo.write(_FLOORS, "slow\n")
    repo.write("suite", f'test "$(cat {_FLOORS})" = slow && echo fast > {_FLOORS}\n')
    repo.git("add", "suite")
    done = repo.commit()
    assert done.returncode == 0, done.stdout + done.stderr
    assert repo.read(_FLOORS) == "fast\n"
