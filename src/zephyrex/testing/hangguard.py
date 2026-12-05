# SPDX-License-Identifier: AGPL-3.0-or-later
"""A per-test hang guard, without pytest-timeout.

A test that hangs holds its xdist worker until the job's own timeout: one
JSONDepthMiddleware request stalled a worker for 55 minutes (sf-data-06),
most of a lane. This plugin gives each phase of a test (setup, call,
teardown) a limit. When it runs out, every thread's stack goes to stderr
(captured with the test's report), and the test fails where it was stuck.
The worker then goes on to the next test.

The limit, first match wins:
  * ``@pytest.mark.timeout(seconds)`` on the test, class or module
    (the marker pytest-timeout reads, so the two never disagree);
  * ``test_config.timeout`` on an AbstractTest class;
  * the ``ZEPHYREX_TEST_TIMEOUT`` environment variable;
  * 300 seconds.
Zero or less turns the guard off for that test.

It does not use SIGALRM: DatabaseManager's SQLite REGEXP function sets and
cancels ``signal.alarm`` around each match, which would cancel the guard. A
watchdog thread signals the main thread with SIGUSR2 instead; the handler
fails the test there. A test that has not stopped a minute after that (stuck
in C code that never returns to Python) gets its stacks dumped again, and the
worker exits so xdist replaces it, rather than holding the lane.

Off when pytest-timeout is installed (it owns the marker then), when
debugging with ``--pdb``, and where there is no SIGUSR2 (Windows).
"""

import faulthandler
import os
import signal
import threading
from typing import Any, Iterator, Optional

import pytest

ENV_VAR = "ZEPHYREX_TEST_TIMEOUT"
DEFAULT_SECONDS = 300.0
# How long a test that was told to fail gets to stop before the worker exits.
GRACE_SECONDS = 60.0
# The exit status of a worker the guard ended.
ABANDONED_EXIT = 70

_SIGNAL = getattr(signal, "SIGUSR2", None)


class _State:
    enabled = False
    watch: Optional["_Watch"] = None


def limit_for(item: Any, environ: Any = os.environ) -> float:
    """The limit, in seconds, for ``item``: its timeout marker, its class's
    ``test_config.timeout``, ``ZEPHYREX_TEST_TIMEOUT``, else the default."""
    marker = item.get_closest_marker("timeout")
    if marker is not None:
        value = marker.args[0] if marker.args else marker.kwargs.get("timeout")
        if value is not None:
            return float(value)
    config = getattr(getattr(item, "cls", None), "test_config", None)
    configured = getattr(config, "timeout", None)
    if isinstance(configured, (int, float)) and not isinstance(configured, bool):
        return float(configured)
    raw = environ.get(ENV_VAR, "").strip()
    if raw:
        try:
            return float(raw)
        except ValueError:
            pass
    return DEFAULT_SECONDS


def _dump_stacks(heading: str) -> None:
    # File descriptor 2: under pytest's fd capture this lands in the test's
    # captured stderr, which its failure report shows.
    try:
        os.write(2, f"\n+++ hang guard: {heading}\n".encode())
        faulthandler.dump_traceback(file=2, all_threads=True)
    except OSError:
        pass


class _Watch:
    """The limit on one phase of one test."""

    def __init__(self, nodeid: str, phase: str, seconds: float) -> None:
        self.nodeid = nodeid
        self.phase = phase
        self.seconds = seconds
        self.fired = False
        self._main = threading.main_thread().ident
        self._timer = threading.Timer(seconds, self._expire)
        self._timer.name = "zephyrex-hangguard"
        self._timer.daemon = True
        self._abandon: Optional[threading.Timer] = None

    def message(self) -> str:
        return (
            f"{self.nodeid} ({self.phase}) ran past its {self.seconds:g} s hang "
            f"limit; every thread's stack is in the captured stderr. Raise the "
            f"limit with @pytest.mark.timeout(seconds) or {ENV_VAR}."
        )

    def start(self) -> None:
        self._timer.start()

    def _expire(self) -> None:
        self.fired = True
        _dump_stacks(
            f"{self.nodeid} ({self.phase}) still running after " f"{self.seconds:g} s"
        )
        self._abandon = threading.Timer(GRACE_SECONDS, self._give_up)
        self._abandon.name = "zephyrex-hangguard-grace"
        self._abandon.daemon = True
        self._abandon.start()
        if _SIGNAL is not None and self._main is not None:
            signal.pthread_kill(self._main, _SIGNAL)

    def _give_up(self) -> None:
        _dump_stacks(
            f"{self.nodeid} did not stop {GRACE_SECONDS:g} s after "
            "it was failed; ending this worker"
        )
        os._exit(ABANDONED_EXIT)

    def stop(self) -> None:
        self._timer.cancel()
        if self._abandon is not None:
            self._abandon.cancel()


def _on_signal(signum: int, frame: Any) -> None:
    watch = _State.watch
    if watch is not None and watch.fired:
        _State.watch = None
        pytest.fail(watch.message(), pytrace=True)


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers",
        "timeout(seconds): this test's hang limit (zephyrex.testing.hangguard)",
    )
    if (
        _SIGNAL is None
        or config.pluginmanager.hasplugin("timeout")
        or config.getoption("usepdb", False)
        or threading.current_thread() is not threading.main_thread()
    ):
        return
    signal.signal(_SIGNAL, _on_signal)
    _State.enabled = True


def _guard(item: pytest.Item, phase: str) -> Iterator[None]:
    seconds = limit_for(item) if _State.enabled else 0.0
    if seconds <= 0 or threading.current_thread() is not threading.main_thread():
        yield
        return
    watch = _Watch(item.nodeid, phase, seconds)
    _State.watch = watch
    watch.start()
    try:
        yield
    finally:
        # Cleared first: a signal already on its way then finds no watch and
        # does nothing, rather than failing the hook after the test ended.
        if _State.watch is watch:
            _State.watch = None
        watch.stop()


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_setup(item: pytest.Item) -> Iterator[None]:
    yield from _guard(item, "setup")


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_call(item: pytest.Item) -> Iterator[None]:
    yield from _guard(item, "call")


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_teardown(item: pytest.Item) -> Iterator[None]:
    yield from _guard(item, "teardown")
