# SPDX-License-Identifier: AGPL-3.0-or-later
"""The per-test hang guard: a hung test fails at its limit with every
thread's stack in its report, and the next test runs."""

import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from zephyrex.testing import hangguard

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
        timeout=110,
    )


@pytest.mark.skipif(hangguard._SIGNAL is None, reason="needs SIGUSR2 (POSIX)")
@pytest.mark.timeout(120)
def test_a_hung_test_fails_at_its_limit_and_the_next_one_runs(tmp_path):
    started = time.monotonic()
    result = _run_hung_module(tmp_path, "2")
    took = time.monotonic() - started
    out = result.stdout + result.stderr

    assert "2 failed, 1 passed" in out, out[-4000:]
    # The sleep (limit 2 s from the environment) and the event wait (1 s
    # from the marker) both ended at their limits, far short of 120 s.
    assert took < 60, out[-4000:]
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
