# SPDX-License-Identifier: AGPL-3.0-or-later
"""Every collected test runs: the suite's scheduler hands out the tests it
holds for last, and a run in which one is lost anyway fails and names it.
Real nested sessions, since what went wrong was between the scheduler and
xdist's own session loop."""

import os
import re
import subprocess
import sys
import textwrap
from pathlib import Path
from typing import Dict, List

import pytest

from zephyrex.testing.completeness import without_result

# Only stops a wedged session (see HangGuard_test on a loaded runner).
_SESSION_BOUND_SECONDS = 300

_SRC = Path(__file__).resolve().parents[2]

_ORDER_LOG = "ORDER_LOG"

# Notes when each test starts and ends, across workers.
_CONFTEST = textwrap.dedent("""
    import os
    import time

    import pytest


    @pytest.fixture(autouse=True)
    def noted(request):
        def note(what):
            with open(os.environ["ORDER_LOG"], "a") as log:
                log.write(f"{what} {request.node.nodeid}\\n")

        note("start")
        yield
        note("end")
    """)

_HELD = textwrap.dedent("""
    import pytest


    class TestSpeed:
        @pytest.mark.parametrize("size", [1, 2, 3])
        def test_scales(self, size):
            pass


    def test_boots():
        pass
    """)


def _module(tests: int, seconds: float = 0.0) -> str:
    body = "import time\n"
    for i in range(tests):
        body += f"\n\ndef test_{i}():\n    time.sleep({seconds})\n"
    return body


def _run(
    tmp_path: Path, files: Dict[str, str], *args: str
) -> subprocess.CompletedProcess:
    (tmp_path / "pytest.ini").write_text("[pytest]\n")
    (tmp_path / "conftest.py").write_text(_CONFTEST)
    for name, content in files.items():
        (tmp_path / name).write_text(content)
    env = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join([str(_SRC), str(tmp_path)]),
        _ORDER_LOG: str(tmp_path / "order.log"),
    }
    env.pop("PYTEST_XDIST_WORKER", None)
    env.pop("PYTEST_ADDOPTS", None)
    command = [sys.executable, "-m", "pytest", "-p", "no:cacheprovider"]
    command += ["-p", "zephyrex.testing.completeness", "-o", "addopts=", *args]
    return subprocess.run(
        command,
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=_SESSION_BOUND_SECONDS,
    )


def _order(tmp_path: Path) -> List[str]:
    return (tmp_path / "order.log").read_text().splitlines()


def _passed(result: subprocess.CompletedProcess) -> int:
    found = re.search(r"(\d+) passed", result.stdout)
    assert found, result.stdout + result.stderr
    return int(found.group(1))


@pytest.mark.parametrize("workers", ["1", "2", "4"])
@pytest.mark.parametrize(
    "files",
    [
        pytest.param({}, id="only-held"),
        pytest.param({"one_test.py": _module(1)}, id="one-other"),
        pytest.param(
            {"slow_test.py": _module(2, 0.5), "many_test.py": _module(9)},
            id="uneven",
        ),
        pytest.param({f"m{i}_test.py": _module(1) for i in range(7)}, id="many-units"),
    ],
)
def test_the_held_tests_run_last_and_alone(
    tmp_path: Path, workers: str, files: Dict[str, str]
) -> None:
    result = _run(
        tmp_path,
        {**files, "Efficiency_test.py": _HELD},
        *("-p", "conftest_serial", "-n", workers, "--dist", "loadscope"),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    others = sum(content.count("def test_") for content in files.values())
    assert _passed(result) == others + 4
    order = _order(tmp_path)
    assert len(order) == 2 * (others + 4)
    # Every other test had started and ended before the first held one.
    held = [i for i, line in enumerate(order) if "Efficiency_test" in line]
    assert held == list(range(2 * others, len(order)))


def test_one_held_test_alone_does_not_wait_for_ever(tmp_path: Path) -> None:
    """A worker runs its last test only once told nothing follows it."""
    result = _run(
        tmp_path,
        {"Efficiency_test.py": _module(1), "one_test.py": _module(1)},
        *("-p", "conftest_serial", "-n", "2", "--dist", "loadscope"),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert _passed(result) == 2


# Crashes its worker the first time only: xdist runs a crashed worker's
# unfinished tests again, the crashing one too, so one that always crashed
# would use up every restart and end the session. It waits first, since a
# crash can take the last reports with it.
_CRASHES_ONCE = """

def test_crash():
    import os
    from pathlib import Path

    crashed = Path("crashed")
    if not crashed.exists():
        crashed.touch()
        time.sleep(1)
        os._exit(3)
"""


def test_the_held_tests_survive_a_crashed_worker(tmp_path: Path) -> None:
    result = _run(
        tmp_path,
        {
            "Efficiency_test.py": _HELD,
            "crash_test.py": _module(3) + _CRASHES_ONCE,
            "other_test.py": _module(4),
        },
        *("-p", "conftest_serial", "-n", "2", "--dist", "loadscope"),
    )
    output = result.stdout + result.stderr
    assert "NO RESULT" not in output, output
    assert result.returncode == 1, output
    assert "1 failed" in output, output
    # The crash is reported as the failure; run again, that test passes.
    assert _passed(result) == 4 + 4 + 4, output


# A scheduler that loses a test, as the suite's own did.
_LOSING_PLUGIN = textwrap.dedent("""
    from xdist.scheduler.loadscope import LoadScopeScheduling


    class Losing(LoadScopeScheduling):
        def _assign_work_unit(self, node):
            for unit in self.workqueue.values():
                unit.pop("one_test.py::test_1", None)
            super()._assign_work_unit(node)


    def pytest_xdist_make_scheduler(config, log):
        return Losing(config, log)
    """)


def test_a_run_that_loses_a_test_fails_and_names_it(tmp_path: Path) -> None:
    files = {"losing.py": _LOSING_PLUGIN, "one_test.py": _module(3)}
    result = _run(tmp_path, files, "-p", "losing", "-n", "1", "--dist", "loadscope")
    assert _passed(result) == 2
    assert result.returncode == 1, result.stdout + result.stderr
    assert "NO RESULT one_test.py::test_1" in result.stdout


_EVERY_OUTCOME = textwrap.dedent("""
    import pytest


    def test_passes():
        pass


    @pytest.mark.skip(reason="not here")
    def test_is_skipped():
        pass


    @pytest.mark.xfail(reason="known")
    def test_is_expected_to_fail():
        assert False


    def test_skips_itself():
        pytest.skip("found out late")
    """)


@pytest.mark.parametrize("distribution", [[], ["-n", "2", "--dist", "loadscope"]])
def test_every_kind_of_outcome_is_a_result(
    tmp_path: Path, distribution: List[str]
) -> None:
    result = _run(tmp_path, {"kinds_test.py": _EVERY_OUTCOME}, *distribution)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "without a result" not in result.stdout


@pytest.mark.parametrize("args", [["-x"], ["--collect-only"], ["-k", "test_2"]])
def test_a_run_meant_to_be_partial_is_left_alone(
    tmp_path: Path, args: List[str]
) -> None:
    failing = _module(3).replace("time.sleep(0.0)", "assert False", 1)
    result = _run(tmp_path, {"some_test.py": failing}, *args)
    assert "without a result" not in result.stdout + result.stderr


def test_the_missing_are_named_in_order() -> None:
    assert without_result(["a", "b", "c", "d"], {"c", "a"}) == ["b", "d"]
