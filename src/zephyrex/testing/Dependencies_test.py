# SPDX-License-Identifier: AGPL-3.0-or-later
"""A test whose dependency failed is skipped, naming the failure; one whose
dependency was skipped for its own reason, or never ran, still runs (#171).
pytest-dependency stays installed and loaded here, as in a run that replaces
addopts, to show its stricter rule is switched off."""

import os
import subprocess
import sys
import textwrap
from pathlib import Path
from typing import Dict, Tuple
from xml.etree import ElementTree

import pytest

_SESSION_BOUND_SECONDS = 300

_SRC = Path(__file__).resolve().parents[2]

_CHAINS = textwrap.dedent("""
    import pytest


    class TestFailedCreate:
        def test_create(self):
            assert False, "create broke"

        @pytest.mark.dependency(depends=["test_create"], scope="class")
        def test_get(self):
            pass

        @pytest.mark.dependency(depends=["test_get"], scope="class")
        def test_update(self):
            pass


    class TestSkippedCreate:
        def test_create(self):
            pytest.skip("this model has no create route")

        @pytest.mark.dependency(depends=["test_create"], scope="class")
        def test_get(self):
            pass


    class TestUnknownDependency:
        @pytest.mark.dependency(depends=["test_not_here"], scope="class")
        def test_get(self):
            pass


    class TestParametrizedCreate:
        @pytest.mark.parametrize("case", ["good", "bad"])
        def test_create(self, case):
            assert case == "good"

        @pytest.mark.dependency(depends=["test_create"], scope="class")
        def test_get(self):
            pass


    class TestNamedCreate:
        @pytest.mark.dependency(name="create")
        def test_create_by_name(self):
            assert False

        @pytest.mark.dependency(depends=["create"])
        def test_get(self):
            pass


    class TestPassedCreate:
        def test_create(self):
            pass

        @pytest.mark.dependency(depends=["test_create"], scope="class")
        def test_get(self):
            pass
    """)


class _Run:
    """One nested session's outcomes: ``{Class::test: (outcome, message)}``
    from its JUnit report, and its output."""

    def __init__(self, outcomes: Dict[str, Tuple[str, str]], stdout: str):
        self.outcomes = outcomes
        self.stdout = stdout

    def outcome(self, test: str) -> str:
        return self.outcomes[test][0]

    def message(self, test: str) -> str:
        return self.outcomes[test][1]


@pytest.fixture(scope="module")
def chains(tmp_path_factory: pytest.TempPathFactory) -> _Run:
    tmp_path = tmp_path_factory.mktemp("chains")
    (tmp_path / "pytest.ini").write_text("[pytest]\n")
    (tmp_path / "chains_test.py").write_text(_CHAINS)
    env = {**os.environ, "PYTHONPATH": str(_SRC)}
    env.pop("PYTEST_XDIST_WORKER", None)
    env.pop("PYTEST_ADDOPTS", None)
    run = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "zephyrex.testing.dependencies",
            "-p",
            "no:cacheprovider",
            "-p",
            "no:xdist",
            "-p",
            "no:randomly",
            "-o",
            "addopts=",
            "--junitxml=report.xml",
            "chains_test.py",
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=_SESSION_BOUND_SECONDS,
    )
    outcomes: Dict[str, Tuple[str, str]] = {}
    for case in ElementTree.parse(tmp_path / "report.xml").iter("testcase"):
        name = f"{case.get('classname', '').rsplit('.', 1)[-1]}::{case.get('name')}"
        outcome, message = "passed", ""
        for kind in ("failure", "error", "skipped"):
            found = case.find(kind)
            if found is not None:
                outcome, message = kind, str(found.get("message", ""))
        outcomes[name] = (outcome, message)
    return _Run(outcomes, run.stdout)


def test_a_failed_dependency_skips_its_dependents_and_says_why(chains):
    assert chains.outcome("TestFailedCreate::test_create") == "failure"
    assert chains.outcome("TestFailedCreate::test_get") == "skipped"
    get = chains.message("TestFailedCreate::test_get")
    assert "depends on test_create, which failed" in get
    assert "TestFailedCreate::test_create" in get
    # Behind a skip behind a failure: skipped too, naming the first failure.
    assert chains.outcome("TestFailedCreate::test_update") == "skipped"
    assert "TestFailedCreate::test_create" in chains.message(
        "TestFailedCreate::test_update"
    )
    assert "skipped behind a failed dependency: 4" in chains.stdout


def test_a_dependency_skipped_for_its_own_reason_does_not_stop_its_dependent(
    chains,
):
    assert chains.outcome("TestSkippedCreate::test_create") == "skipped"
    assert chains.outcome("TestSkippedCreate::test_get") == "passed"


def test_a_dependency_that_never_ran_does_not_stop_its_dependent(chains):
    assert chains.outcome("TestUnknownDependency::test_get") == "passed"


def test_one_failed_case_of_a_parametrized_dependency_is_a_failure(chains):
    assert chains.outcome("TestParametrizedCreate::test_get") == "skipped"


def test_a_named_dependency_is_found_by_its_name(chains):
    assert chains.outcome("TestNamedCreate::test_get") == "skipped"


def test_a_passed_dependency_lets_its_dependent_run(chains):
    assert chains.outcome("TestPassedCreate::test_get") == "passed"
