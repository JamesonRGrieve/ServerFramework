# SPDX-License-Identifier: AGPL-3.0-or-later
"""The pre-commit gate runs in the repository, and only when what is on disk
is what the commit holds (#250).

Each test commits in a repository of its own through the real hook. Its
``.venv/bin/python`` runs the repository's ``suite`` and ``ratchet`` shell
files in place of pytest and the ratchet."""

import os
import subprocess
from pathlib import Path

import pytest

_HOOK = Path(__file__).resolve().parents[1] / ".githooks" / "pre-commit"
_BOUND_SECONDS = 60
_PYTHON = """#!/usr/bin/env bash
case "$*" in
  "-m pytest"*) echo ran >> .venv/runs; bash ./suite ;;
  "scripts/ratchet-check.py") bash ./ratchet ;;
  *) echo "unexpected: $*"; exit 9 ;;
esac
"""
_BASELINE = ".ratchet-baseline.json"


class _Repo:
    def __init__(self, root: Path):
        self.root = root
        root.mkdir()
        self.git("init", "-q", "-b", "main")
        self.write(".gitignore", ".venv\n*.log\n")
        self.write("suite", "true\n")
        self.write("ratchet", "true\n")
        self.write("other", "\n")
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

    def stage(self, name: str, text: str) -> None:
        self.write(name, text)
        self.git("add", name)

    def suite_ran(self) -> bool:
        return (self.root / ".venv" / "runs").exists()

    def refused(self, *arguments: str) -> str:
        """The output of a commit that must fail and leave HEAD alone."""
        head = self.git("rev-parse", "HEAD")
        done = self.run("commit", "-q", "-m", "change", *arguments)
        assert done.returncode != 0
        assert self.git("rev-parse", "HEAD") == head
        return done.stdout + done.stderr

    def commit(self, *arguments: str) -> None:
        self.git("commit", "-q", "-m", "change", *arguments)


@pytest.fixture
def repo(tmp_path: Path) -> _Repo:
    return _Repo(tmp_path / "repo")


def test_a_clean_change_is_tested_and_committed(repo):
    repo.stage("suite", "true # changed\n")
    repo.commit()
    assert repo.suite_ran()
    assert repo.git("show", "HEAD:suite") == "true # changed\n"


def test_a_failing_suite_stops_the_commit(repo):
    repo.stage("suite", "exit 1\n")
    assert "tests did not pass" in repo.refused()


def test_a_staged_file_edited_again_is_refused(repo):
    repo.stage("suite", "exit 1\n")
    repo.write("suite", "true\n")
    output = repo.refused()
    assert "  suite\n" in output
    assert "unstaged changes" in output
    assert not repo.suite_ran()


def test_an_unstaged_change_in_another_file_is_refused_and_kept(repo):
    """The suite could pass only because of it."""
    repo.stage("suite", "grep -q needed other\n")
    repo.write("other", "needed\n")
    assert "  other\n" in repo.refused()
    assert repo.read("other") == "needed\n"
    assert not repo.suite_ran()


def test_an_untracked_file_is_refused_until_staged(repo):
    repo.stage("suite", "test -f helper\n")
    repo.write("helper", "")
    output = repo.refused()
    assert "  helper\n" in output
    assert "untracked" in output
    repo.git("add", "helper")
    repo.commit()


def test_an_ignored_file_does_not_stop_a_commit(repo):
    repo.write("last.log", "")
    repo.stage("suite", "true # changed\n")
    repo.commit()


def test_a_commit_of_named_paths_leaves_out_what_else_is_staged(repo):
    """Staged for a later commit, it is on disk and not in this one."""
    repo.stage("other", "later\n")
    repo.write("suite", "true # changed\n")
    assert "  other\n" in repo.refused("--", "suite")


def test_a_file_changed_while_the_suite_runs_is_refused(repo):
    repo.stage("suite", "echo edited > other\n")
    assert "changed during the run" in repo.refused()


def test_the_suite_runs_in_the_repository_without_gits_variables(repo):
    repo.stage("suite", f'test "$PWD" = "{repo.root}" && test -z "${{GIT_DIR+x}}"\n')
    repo.stage("ratchet", 'test -z "${GIT_INDEX_FILE+x}"\n')
    repo.commit()


def test_a_ratchet_failure_stops_the_commit(repo):
    repo.stage("ratchet", "exit 1\n")
    assert "ratchet regression" in repo.refused()


def test_an_improved_baseline_is_in_the_commit(repo):
    repo.stage("ratchet", f"echo 2 > {_BASELINE}\n")
    repo.commit()
    assert repo.git("show", f"HEAD:{_BASELINE}") == "2\n"
    assert repo.git("status", "--short") == ""


def test_a_commit_of_named_paths_cannot_take_an_improved_baseline(repo):
    repo.write("ratchet", f"echo 2 > {_BASELINE}\n")
    assert "pathspec" in repo.refused("--", "ratchet")
    # Left on disk, to stage as the message says.
    assert repo.read(_BASELINE) == "2\n"
