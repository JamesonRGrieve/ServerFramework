# SPDX-License-Identifier: AGPL-3.0-or-later
"""The per-test hang guard: a hung test fails at its limit with every
thread's stack in its report, and the next test runs."""

import os
import signal
import subprocess
import sys
import textwrap
import time
from pathlib import Path
from types import SimpleNamespace
from typing import List

import pytest

from zephyrex.testing import hangguard

# A nested pytest session at runner load 79 took over 120 s to start its
# workers and finish (zxs-full-20). The bound only stops a wedged session;
# what a test checks is that its guard ended the session long before any
# bound (the stall it prevents went on for 45 minutes).
_SESSION_BOUND_SECONDS = 300
_ENDED_FAST_SECONDS = 240

_SRC = Path(__file__).resolve().parents[2]

_HUNG_MODULE = textwrap.dedent("""
    import threading
    import time

    import pytest


    def test_sleeps_past_the_limit():
        time.sleep(120)


    @pytest.mark.timeout(1)
    def test_waits_on_an_event_nobody_sets():
        threading.Event().wait()


    def test_after_the_hung_ones():
        assert True
    """)


def _run_hung_module(tmp_path: Path, limit: str) -> subprocess.CompletedProcess:
    (tmp_path / "pytest.ini").write_text("[pytest]\n")
    (tmp_path / "hung_test.py").write_text(_HUNG_MODULE)
    env = {
        **os.environ,
        "PYTHONPATH": str(_SRC),
        hangguard.ENV_VAR: limit,
    }
    env.pop("PYTEST_XDIST_WORKER", None)
    env.pop("PYTEST_ADDOPTS", None)
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "zephyrex.testing.hangguard",
            "-p",
            "no:cacheprovider",
            "-p",
            "no:xdist",
            "-p",
            "no:randomly",
            "-o",
            "addopts=",
            "-q",
            "-rf",
            "hung_test.py",
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=_SESSION_BOUND_SECONDS,
    )


@pytest.mark.skipif(hangguard._SIGNAL is None, reason="needs SIGUSR2 (POSIX)")
@pytest.mark.timeout(_SESSION_BOUND_SECONDS + 60)
def test_a_hung_test_fails_at_its_limit_and_the_next_one_runs(tmp_path):
    started = time.monotonic()
    result = _run_hung_module(tmp_path, "2")
    took = time.monotonic() - started
    out = result.stdout + result.stderr

    assert "2 failed, 1 passed" in out, out[-4000:]
    # The sleep (limit 2 s from the environment) and the event wait (1 s
    # from the marker) both ended at their limits, not at the session bound.
    assert took < _ENDED_FAST_SECONDS, out[-4000:]
    assert "ran past its 2 s hang limit" in out
    assert "ran past its 1 s hang limit" in out
    # Each failure names where the test was stuck and dumps every thread.
    assert "time.sleep(120)" in out
    assert "threading.Event().wait()" in out
    assert "+++ hang guard:" in out


def _item(marker=None, cls=None):
    def get_closest_marker(name):
        return marker if name == "timeout" else None

    return SimpleNamespace(get_closest_marker=get_closest_marker, cls=cls)


def test_the_limit_comes_from_marker_then_class_then_environment():
    marker = SimpleNamespace(args=(5,), kwargs={})
    configured = SimpleNamespace(test_config=SimpleNamespace(timeout=7))
    env = {hangguard.ENV_VAR: "9"}

    assert hangguard.limit_for(_item(marker, configured), env) == 5
    assert hangguard.limit_for(_item(None, configured), env) == 7
    assert hangguard.limit_for(_item(), env) == 9
    assert hangguard.limit_for(_item(), {}) == hangguard.DEFAULT_SECONDS
    assert hangguard.limit_for(_item(), {hangguard.ENV_VAR: "junk"}) == (
        hangguard.DEFAULT_SECONDS
    )
    off = SimpleNamespace(args=(), kwargs={"timeout": 0})
    assert hangguard.limit_for(_item(off), env) == 0


_QUICK_MODULE = textwrap.dedent("""
    def test_reports_at_once():
        assert True
    """)

_FROZEN_MODULE = textwrap.dedent("""
    import os
    import signal
    import time


    def test_freezes_its_worker():
        # The quick module's worker reports first; then this worker stops:
        # it can neither run nor report, like a worker waiting on a futex.
        time.sleep(2)
        os.kill(os.getpid(), signal.SIGSTOP)
    """)


def _processes_in(directory: Path) -> List[int]:
    """Processes whose working directory is ``directory`` (Linux)."""
    found = []
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            if os.readlink(f"/proc/{entry}/cwd") == str(directory):
                found.append(int(entry))
        except OSError:
            continue
    return found


@pytest.mark.skipif(not os.path.isdir("/proc"), reason="reads /proc")
@pytest.mark.skipif(not hasattr(signal, "SIGSTOP"), reason="POSIX only")
@pytest.mark.timeout(_SESSION_BOUND_SECONDS + 60)
def test_a_stalled_session_ends_fast_and_takes_its_workers_with_it(tmp_path):
    """sf-cli-118c: after a worker crashed and was replaced, the controller
    and every worker waited for 45 minutes with no test running, where no
    worker's guard could fire. The controller's stall guard ends the session
    with status 71 and kills its workers."""
    pytest.importorskip("xdist")
    (tmp_path / "pytest.ini").write_text("[pytest]\n")
    (tmp_path / "quick_test.py").write_text(_QUICK_MODULE)
    (tmp_path / "frozen_test.py").write_text(_FROZEN_MODULE)
    env = {
        **os.environ,
        "PYTHONPATH": str(_SRC),
        hangguard.STALL_ENV_VAR: "6",
        hangguard.ENV_VAR: "0",
    }
    env.pop("PYTEST_XDIST_WORKER", None)
    env.pop("PYTEST_ADDOPTS", None)
    command = [sys.executable, "-m", "pytest", "-p", "zephyrex.testing.hangguard"]
    command += ["-p", "no:cacheprovider", "-p", "no:randomly", "-o", "addopts="]
    command += ["-n", "2", "--dist", "loadfile", "-q"]
    command += ["quick_test.py", "frozen_test.py"]
    started = time.monotonic()
    try:
        result = subprocess.run(
            command,
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            timeout=_SESSION_BOUND_SECONDS,
        )
    finally:
        # A worker the guard did not end is still stopped: never leave one.
        leftover = _processes_in(tmp_path)
        for pid in leftover:
            os.kill(pid, signal.SIGKILL)
    took = time.monotonic() - started
    out = result.stdout + result.stderr

    assert result.returncode == hangguard.STALLED_EXIT, out[-4000:]
    assert "+++ stall guard: no test has reported for 6 s" in out
    assert "frozen_test.py::test_freezes_its_worker" in out
    assert took < _ENDED_FAST_SECONDS, out[-4000:]
    assert leftover == [], f"workers left behind: {leftover}"


def test_the_stall_limit_follows_the_test_limit():
    default = 3 * hangguard.DEFAULT_SECONDS + 2 * hangguard.GRACE_SECONDS
    assert hangguard.stall_limit({}) == default
    assert hangguard.stall_limit({hangguard.ENV_VAR: "100"}) == 300 + 120
    assert hangguard.stall_limit({hangguard.ENV_VAR: "0"}) == 0
    assert hangguard.stall_limit({hangguard.STALL_ENV_VAR: "45"}) == 45
    assert hangguard.stall_limit({hangguard.STALL_ENV_VAR: "0"}) == 0
