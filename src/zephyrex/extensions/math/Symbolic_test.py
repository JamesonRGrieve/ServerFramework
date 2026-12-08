# SPDX-License-Identifier: AGPL-3.0-or-later
"""Safe symbolic mathematics: the whitelist parser (no code runs, no
unbounded power), the four operations, and the worker process (its
timeout, its recovery, its memory ceiling)."""

import os
import sys
import threading
import time

import pytest
import sympy

import zephyrex.extensions.math.Symbolic as symbolic

from zephyrex.extensions.math.Symbolic import (
    MAX_EXPRESSION_LENGTH,
    WORKER_MEMORY_BYTES,
    RefusedInput,
    SymbolicTimeout,
    SymbolicWorker,
    answer,
    calculate,
    differentiate,
    integrate,
    parse_equation,
    parse_expression,
    solve,
)

# SymPy spends well over the test timeout on this integral.
SLOW_INTEGRAND = "exp(x^x)*sin(x)^7/(1+x^9)"
# The worker started after a kill imports SymPy before it answers: past 2 s on
# the build runner while the suite fills its cores. This limit only stops a hang.
RECOVERY_TIMEOUT_SECONDS = 120.0
x = sympy.Symbol("x")


@pytest.fixture
def worker():
    started = SymbolicWorker()
    yield started
    started.stop()


class TestParser:
    @pytest.mark.parametrize(
        "text, value",
        [
            ("2 + 3 * 4", 14),
            ("2^10", 1024),
            ("-3 + 5", 2),
            ("7 % 3", 1),
            ("sqrt(16)", 4),
            ("log(8, 2)", 3),
            ("abs(-2.5)", sympy.Float(2.5)),
        ],
    )
    def test_numbers(self, text, value):
        assert parse_expression(text) == value

    def test_symbols_and_constants(self):
        assert parse_expression("x^2 + pi") == x**2 + sympy.pi
        assert parse_expression("e^x") == sympy.exp(x)
        assert parse_expression("I^2") == -1

    @pytest.mark.parametrize(
        "text",
        [
            "__import__('os').getpid()",
            "x.__class__",
            "().__class__.__bases__",
            "[x for x in range(9)]",
            "lambda: 1",
            "open('/etc/passwd')",
            "Symbol('x')",
            "sin(x, y)",
            "sin(x=1)",
            "'text'",
            "True",
            "x if 1 else 2",
            "sin",
        ],
    )
    def test_anything_beyond_the_whitelist_is_refused(self, text):
        """sympify would eval these; the old solve_equation did."""
        with pytest.raises(RefusedInput):
            parse_expression(text)

    def test_no_code_runs(self):
        """The pid would come back if the text were evaluated."""
        with pytest.raises(RefusedInput):
            solve("__import__('os').getpid()", None)

    @pytest.mark.parametrize("text", ["9^9^9^9", "10^100000", "2^(10^6)"])
    def test_a_huge_power_is_refused_before_it_is_computed(self, text):
        started = time.monotonic()
        with pytest.raises(RefusedInput):
            parse_expression(text)
        assert time.monotonic() - started < 1

    def test_a_large_but_bounded_power(self):
        assert parse_expression("2^1000") == 2**1000

    def test_length_limit(self):
        with pytest.raises(RefusedInput):
            parse_expression("1+" * MAX_EXPRESSION_LENGTH + "1")

    def test_equations(self):
        assert parse_equation("x^2 = 4") == sympy.Eq(x**2, 4)
        assert parse_equation("x^2 == 4") == sympy.Eq(x**2, 4)
        assert parse_equation("x - 1") == sympy.Eq(x - 1, 0)
        with pytest.raises(RefusedInput):
            parse_equation("x = 1 = 2")


class TestOperations:
    def test_calculate(self):
        assert calculate("sqrt(8)") == {
            "result": "2*sqrt(2)",
            "decimal": "2.82842712474619",
        }

    def test_calculate_takes_numbers_only(self):
        with pytest.raises(RefusedInput):
            calculate("x + 1")

    def test_division_by_zero_is_complex_infinity(self):
        assert calculate("1/0")["result"] == "zoo"

    def test_solve(self):
        assert solve("x^2 = 4", None) == {"variable": "x", "solutions": ["-2", "2"]}
        assert solve("a*y - 6", "y") == {"variable": "y", "solutions": ["6/a"]}

    def test_solve_needs_the_variable_when_there_are_several(self):
        with pytest.raises(RefusedInput):
            solve("a*y - 6", None)

    def test_differentiate(self):
        assert differentiate("x^3", "x", 1) == {"result": "3*x**2"}
        assert differentiate("x^3", "x", 2) == {"result": "6*x"}

    def test_integrate(self):
        assert integrate("2*x", "x", None, None) == {
            "result": "x**2",
            "evaluated": True,
        }
        assert integrate("x^2", "x", "0", "3") == {"result": "9", "evaluated": True}
        assert integrate("exp(-x^2)", "x", "-oo", "oo")["result"] == "sqrt(pi)"

    def test_answer_types_sympys_refusal(self):
        status, reason = answer("solve", ["x^x^x - 3*sin(x) = log(x)", None])
        assert status == "refused" and "generators" in reason

    def test_answer_refuses_an_unknown_operation(self):
        assert answer("format_disk", [])[0] == "error"


class TestWorker:
    def test_round_trip(self, worker):
        assert worker.run("calculate", "6*7") == (
            "ok",
            {"result": "42", "decimal": "42.0000000000000"},
        )
        assert worker.run("calculate", "x")[0] == "refused"

    def test_a_long_computation_is_killed_and_the_worker_recovers(self):
        worker = SymbolicWorker(timeout_seconds=2.0)
        try:
            # Started first: the kill is timed from the computation, not
            # from a cold start a loaded host stretches.
            assert worker.run("calculate", "1")[0] == "ok"
            started = time.monotonic()
            with pytest.raises(SymbolicTimeout):
                worker.run("integrate", SLOW_INTEGRAND, "x", None, None)
            assert time.monotonic() - started < 5
            worker.timeout_seconds = RECOVERY_TIMEOUT_SECONDS
            assert worker.run("calculate", "1+1")[0] == "ok"
        finally:
            worker.stop()

    @pytest.mark.skipif(not sys.platform.startswith("linux"), reason="reads /proc")
    def test_the_worker_has_a_memory_ceiling(self, worker):
        worker.run("calculate", "1")
        assert worker._process is not None
        with open(f"/proc/{worker._process.pid}/limits") as limits:
            line = next(row for row in limits if row.startswith("Max address space"))
        assert line.split()[3] == str(WORKER_MEMORY_BYTES)

    def test_a_dead_worker_is_replaced(self, worker):
        worker.run("calculate", "1")
        assert worker._process is not None
        os.kill(worker._process.pid, 9)
        worker._process.wait()
        assert worker.run("calculate", "2")[0] == "ok"


# A refusal comes within the busy wait; this bound only stops a hang (the old
# worker queued every caller behind its lock with no limit).
HANG_SECONDS = 60.0


def _in_thread(worker, *request):
    """Start ``worker.run(*request)`` in a thread: the thread, and the dict
    that will hold what it returned or raised."""
    outcome = {}

    def call():
        try:
            outcome["returned"] = worker.run(*request)
        except Exception as exc:  # noqa: BLE001 - the outcome is the test's
            outcome["raised"] = exc

    thread = threading.Thread(target=call, daemon=True)
    thread.start()
    return thread, outcome


class TestBusyWorker:
    def test_a_caller_does_not_queue_behind_a_held_worker(self):
        # The default wait, so this runs against the old worker too: there it
        # queues until HANG_SECONDS and fails.
        worker = SymbolicWorker()
        assert worker._lock.acquire()
        try:
            started = time.monotonic()
            thread, outcome = _in_thread(worker, "calculate", "1+1")
            thread.join(HANG_SECONDS)
            assert not thread.is_alive(), "the caller queued behind the worker"
            assert isinstance(outcome.get("raised"), symbolic.SymbolicBusy)
            assert time.monotonic() - started < 5
        finally:
            worker._lock.release()
            worker.stop()

    def test_a_slow_computation_turns_other_callers_away(self):
        worker = SymbolicWorker(timeout_seconds=3.0, busy_wait_seconds=0.2)
        try:
            slow, slow_outcome = _in_thread(
                worker, "integrate", SLOW_INTEGRAND, "x", None, None
            )
            deadline = time.monotonic() + HANG_SECONDS
            while not worker._lock.locked() and time.monotonic() < deadline:
                time.sleep(0.01)
            other, outcome = _in_thread(worker, "calculate", "2+2")
            other.join(HANG_SECONDS)
            assert not other.is_alive(), "the caller queued behind the worker"
            assert isinstance(outcome.get("raised"), symbolic.SymbolicBusy)
            slow.join(HANG_SECONDS)
            assert isinstance(slow_outcome.get("raised"), SymbolicTimeout)
            # The worker is free again and serves the next call.
            worker.timeout_seconds = RECOVERY_TIMEOUT_SECONDS
            assert worker.run("calculate", "2+2")[0] == "ok"
        finally:
            worker.stop()

    def test_a_refusal_or_an_answer_leaves_the_worker_free(self, worker):
        worker.busy_wait_seconds = 0.2
        assert worker._lock.acquire()
        with pytest.raises(symbolic.SymbolicBusy):
            worker.run("calculate", "1")
        worker._lock.release()
        assert worker.run("calculate", "x")[0] == "refused"
        assert not worker._lock.locked()
        assert worker.run("calculate", "3*3")[0] == "ok"
        assert not worker._lock.locked()

    def test_a_timeout_leaves_the_worker_free(self):
        worker = SymbolicWorker(timeout_seconds=2.0, busy_wait_seconds=0.2)
        try:
            with pytest.raises(SymbolicTimeout):
                worker.run("integrate", SLOW_INTEGRAND, "x", None, None)
            assert not worker._lock.locked()
        finally:
            worker.stop()

    def test_callers_in_turn_are_all_answered(self, worker):
        results = [worker.run("calculate", f"{n}+1") for n in range(3)]
        assert [status for status, _ in results] == ["ok", "ok", "ok"]


def _starting_late(monkeypatch, seconds: float, first_line: str = "") -> list:
    """Make each new worker start ``seconds`` late (a loaded host), or print
    ``first_line`` instead of serving; returns the processes started."""
    import subprocess

    real_popen = subprocess.Popen
    started: list = []

    def popen(args, **kwargs):
        script = args[-1]
        if first_line:
            code = f"print({first_line!r}, flush=True); import sys; sys.stdin.read()"
        else:
            code = (
                f"import time, runpy, sys; time.sleep({seconds}); "
                f"sys.argv = [{script!r}]; runpy.run_path({script!r}, run_name='__main__')"
            )
        process = real_popen([sys.executable, "-c", code], **kwargs)
        started.append(process)
        return process

    monkeypatch.setattr(subprocess, "Popen", popen)
    return started


class TestWorkerStart:
    """The answer timeout covers the computation only: a new worker's start
    (an interpreter and SymPy's import, which a busy host stretches past the
    timeout) has its own budget. sf-tests: the first request after a start
    timed out on a loaded runner, as it would on a busy server."""

    def test_a_slow_start_does_not_count_against_the_answer_timeout(self, monkeypatch):
        _starting_late(monkeypatch, 2.0)
        worker = SymbolicWorker(timeout_seconds=1.0)
        try:
            assert worker.run("calculate", "1+1")[0] == "ok"
        finally:
            worker.stop()

    def test_a_worker_that_misses_its_start_budget_is_killed_and_replaced(
        self, monkeypatch
    ):
        started = _starting_late(monkeypatch, 30.0)
        worker = SymbolicWorker(start_seconds=1.0)
        try:
            assert worker.run("calculate", "1") == ("error", "the worker did not start")
            assert worker._process is None
            assert started[0].returncode is not None, "the late worker was not reaped"
            monkeypatch.undo()
            # A real start now, on a host as loaded as it may be.
            worker.start_seconds = RECOVERY_TIMEOUT_SECONDS
            assert worker.run("calculate", "2")[0] == "ok"
        finally:
            worker.stop()

    def test_any_other_first_line_is_a_protocol_error(self, monkeypatch):
        started = _starting_late(monkeypatch, 0.0, first_line="hello")
        worker = SymbolicWorker(start_seconds=30.0)
        try:
            assert worker.run("calculate", "1") == ("error", "the worker did not start")
            assert started[0].returncode is not None, "the worker was not killed"
        finally:
            worker.stop()

    def test_the_start_budget_is_the_math_extensions_setting(self, monkeypatch):
        from zephyrex.extensions.math.EXT_Math import EXT_Math
        from zephyrex.extensions.math.Symbolic import (
            SYMBOLIC_START_SECONDS_SETTING,
            symbolic_start_seconds,
        )

        assert SYMBOLIC_START_SECONDS_SETTING in EXT_Math._env
        monkeypatch.setenv(SYMBOLIC_START_SECONDS_SETTING, "7")
        assert symbolic_start_seconds() == 7
