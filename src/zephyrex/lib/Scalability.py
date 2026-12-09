# SPDX-License-Identifier: AGPL-3.0-or-later
"""Big-O complexity assertion utilities for scalability tests.

Fits T(n) = a * n^k via log-log linear regression and asserts the observed
exponent k stays within configured bounds. Per-layer abstract scalability
tests (database, BLL, endpoints) consume this module to detect algorithmic
regressions: N+1 queries, accidental O(n^2) loops, memory blow-ups.

Three orthogonal metric axes are supported:

- TIME: wall-clock seconds via time.perf_counter
- QUERY_COUNT: SQLAlchemy cursor executions per call (catches N+1 explicitly)
- MEMORY: peak tracemalloc allocation in bytes

The user-facing entry point is `assert_scaling_within_bounds`. Tests pass an
operation `f(n)` that performs the workload at input size n, plus a
`ScalabilityProfile` declaring the n values, metrics, and thresholds to use.
The function executes the workload at every n, fits the curve, and raises
AssertionError with a human-readable summary if the observed exponent
exceeds the configured maximum.

Design choices:
- Time and memory samples are best-of-runs (min): their noise only ever
  adds (GC, the OS, another thread allocating while tracemalloc traces the
  whole process, a cache filled once), so the least of the runs is the
  operation's own cost. Query samples use the median (low-noise integers).
- A fit over its maximum exponent whose R^2 is below RELIABLE_R_SQUARED
  is measured once more before it fails: scattered samples (n=4 -> 48 kB,
  n=9 -> 42 kB, n=21 -> 727 kB) are noise, not growth. A real regression
  fits well and fails at once; a noisy one that repeats still fails.
- The fit uses ordinary least-squares in log-log space — robust enough for
  3-5 data points and zero-dependency.
- Defaults err on the strict side for query count (max k = 0.4, i.e.,
  near-constant queries) because N+1 regressions look exactly like k = 1
  scaling and we want them caught.
"""

import gc
import math
import statistics
import time
import tracemalloc
from contextlib import contextmanager
from dataclasses import dataclass, field
from enum import Enum
from typing import Callable, Dict, Iterator, List, Optional

from sqlalchemy import event
from sqlalchemy.engine import Engine


class ScalingMetric(str, Enum):
    TIME = "time"
    QUERY_COUNT = "query_count"
    MEMORY = "memory"


@dataclass(frozen=True)
class MeasurementSample:
    n: int
    metric: ScalingMetric
    value: float


@dataclass(frozen=True)
class PowerLawFit:
    coefficient: float
    exponent: float
    r_squared: float
    point_count: int


@dataclass(frozen=True)
class ScalabilityThreshold:
    metric: ScalingMetric
    expected_exponent: float
    max_exponent: float
    min_r_squared: float = 0.5
    floor_value: float = 0.0


@dataclass(frozen=True)
class ScalingResult:
    metric: ScalingMetric
    samples: List[MeasurementSample]
    fit: PowerLawFit
    headroom: float
    passed: bool
    threshold: ScalabilityThreshold

    def assertion_message(self) -> str:
        sample_str = ", ".join(f"n={s.n} -> {s.value:.6g}" for s in self.samples)
        return (
            f"{self.metric.value} scaling regressed: observed Big-O exponent "
            f"k={self.fit.exponent:.3f} (R^2={self.fit.r_squared:.3f}) exceeds "
            f"max {self.threshold.max_exponent} (ideal "
            f"{self.threshold.expected_exponent}). Samples: [{sample_str}]"
        )


DEFAULT_THRESHOLDS: Dict[ScalingMetric, ScalabilityThreshold] = {
    ScalingMetric.TIME: ScalabilityThreshold(
        metric=ScalingMetric.TIME,
        expected_exponent=1.0,
        max_exponent=1.4,
        min_r_squared=0.5,
        floor_value=1e-5,
    ),
    ScalingMetric.QUERY_COUNT: ScalabilityThreshold(
        metric=ScalingMetric.QUERY_COUNT,
        expected_exponent=0.0,
        max_exponent=0.4,
        min_r_squared=0.0,
        floor_value=0.0,
    ),
    ScalingMetric.MEMORY: ScalabilityThreshold(
        metric=ScalingMetric.MEMORY,
        expected_exponent=1.0,
        max_exponent=1.4,
        min_r_squared=0.5,
        floor_value=1.0,
    ),
}


def fit_power_law(samples: List[MeasurementSample]) -> PowerLawFit:
    usable = [s for s in samples if s.n > 0 and s.value > 0]
    if len(usable) < 2:
        return PowerLawFit(0.0, 0.0, 0.0, len(usable))
    log_n = [math.log(s.n) for s in usable]
    log_v = [math.log(s.value) for s in usable]
    count = len(usable)
    mean_x = sum(log_n) / count
    mean_y = sum(log_v) / count
    cov = sum((x - mean_x) * (y - mean_y) for x, y in zip(log_n, log_v))
    var_x = sum((x - mean_x) ** 2 for x in log_n)
    if var_x == 0:
        return PowerLawFit(math.exp(mean_y), 0.0, 1.0, count)
    k = cov / var_x
    log_a = mean_y - k * mean_x
    ss_res = sum((y - (log_a + k * x)) ** 2 for x, y in zip(log_n, log_v))
    ss_tot = sum((y - mean_y) ** 2 for y in log_v)
    r_squared = 1 - ss_res / ss_tot if ss_tot > 0 else 1.0
    return PowerLawFit(math.exp(log_a), k, r_squared, count)


def evaluate_scaling(
    samples: List[MeasurementSample], threshold: ScalabilityThreshold
) -> ScalingResult:
    if not samples:
        raise ValueError("evaluate_scaling requires at least one sample")
    if any(s.metric != threshold.metric for s in samples):
        raise ValueError(
            f"sample metric mismatch: threshold is for {threshold.metric.value}"
        )
    cleaned = [s for s in samples if s.value > threshold.floor_value]
    fit = fit_power_law(cleaned if len(cleaned) >= 2 else samples)
    headroom = threshold.max_exponent - fit.exponent
    if fit.exponent <= threshold.expected_exponent:
        passed = True
    elif fit.exponent <= threshold.max_exponent:
        passed = fit.r_squared >= threshold.min_r_squared or fit.point_count < 3
    else:
        passed = False
    return ScalingResult(
        metric=threshold.metric,
        samples=samples,
        fit=fit,
        headroom=headroom,
        passed=passed,
        threshold=threshold,
    )


@contextmanager
def measure_time() -> Iterator[Callable[[], float]]:
    """Wall-clock seconds of the block, with garbage collection held off.

    A collection triggered inside the block would be timed as the
    operation's own. Holding it off keeps it out without paying for a full
    collection before every sample, which on a test worker's heap (every app
    built so far) costs far more than the operations measured.
    """
    was_enabled = gc.isenabled()
    gc.disable()
    elapsed = [0.0]
    start = time.perf_counter()
    try:
        yield lambda: elapsed[0]
    finally:
        elapsed[0] = time.perf_counter() - start
        if was_enabled:
            gc.enable()


@contextmanager
def measure_memory() -> Iterator[Callable[[], int]]:
    """Peak bytes allocated in the block, above what was traced when it
    started: inside a block that is already tracing, the outer block's
    allocations are not counted as this one's."""
    started_here = not tracemalloc.is_tracing()
    if started_here:
        tracemalloc.start()
    tracemalloc.reset_peak()
    baseline, _ = tracemalloc.get_traced_memory()
    peak = [0]
    try:
        yield lambda: peak[0]
    finally:
        _, peak_now = tracemalloc.get_traced_memory()
        peak[0] = max(0, peak_now - baseline)
        if started_here:
            tracemalloc.stop()


class QueryCounter:
    """Counts SQLAlchemy cursor executions on an engine for the lifetime of
    the context. Listener is removed on exit so concurrent counters never
    cross-contaminate."""

    def __init__(self, engine: Engine):
        self._engine = engine
        self._count = 0
        self._listener: Optional[Callable] = None

    def __enter__(self) -> "QueryCounter":
        self._count = 0

        def _on_execute(conn, cursor, statement, parameters, context, executemany):
            self._count += 1

        self._listener = _on_execute
        event.listen(self._engine, "before_cursor_execute", self._listener)
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:  # type: ignore[exit-return]
        if self._listener is not None:
            event.remove(self._engine, "before_cursor_execute", self._listener)
            self._listener = None
        return False

    @property
    def count(self) -> int:
        return self._count


def _validate_probe(
    n_values: List[int],
    metric: ScalingMetric,
    repetitions: int,
    engine: Optional[Engine],
) -> None:
    if repetitions < 1:
        raise ValueError("repetitions must be >= 1")
    if len(n_values) < 2:
        raise ValueError("need at least 2 n_values to fit a curve")
    if any(n <= 0 for n in n_values):
        raise ValueError("n_values must be positive")
    if metric == ScalingMetric.QUERY_COUNT and engine is None:
        raise ValueError("query_count metric requires a SQLAlchemy engine")


def _sample_at(
    operation: Callable[[int], None],
    n: int,
    metric: ScalingMetric,
    repetitions: int,
    engine: Optional[Engine],
    setup: Optional[Callable[[int], None]],
    teardown: Optional[Callable[[int], None]],
    size: Optional[Callable[[], int]],
) -> MeasurementSample:
    if setup is not None:
        setup(n)
    # The input the operation really sees: rows other work left behind, or a
    # page cap, make it differ from the n asked for.
    actual = size() if size is not None else n
    runs: List[float] = []
    for _ in range(repetitions):
        if metric == ScalingMetric.TIME:
            with measure_time() as get_value:
                operation(n)
            runs.append(get_value())
        elif metric == ScalingMetric.MEMORY:
            with measure_memory() as get_value:
                operation(n)
            runs.append(float(get_value()))
        else:
            with QueryCounter(engine) as counter:  # type: ignore[arg-type]
                operation(n)
            runs.append(float(counter.count))
    if teardown is not None:
        teardown(n)
    value = (
        statistics.median(runs) if metric == ScalingMetric.QUERY_COUNT else min(runs)
    )
    return MeasurementSample(n=actual, metric=metric, value=value)


def collect_samples(
    operation: Callable[[int], None],
    n_values: List[int],
    metric: ScalingMetric,
    repetitions: int,
    engine: Optional[Engine] = None,
    setup: Optional[Callable[[int], None]] = None,
    teardown: Optional[Callable[[int], None]] = None,
    size: Optional[Callable[[], int]] = None,
) -> List[MeasurementSample]:
    """Measure ``operation`` at each n. With ``size``, each sample is placed
    at the input size ``size()`` reports after setup, not at n."""
    _validate_probe(n_values, metric, repetitions, engine)
    return [
        _sample_at(operation, n, metric, repetitions, engine, setup, teardown, size)
        for n in n_values
    ]


# A fit needs inputs that differ by at least this factor to read an exponent.
MIN_PROBE_RANGE = 3.0
# How far a narrow probe may grow the seeded n (geometrically) to widen it.
MAX_PROBE_N = 200


def probe_range(samples: List[MeasurementSample]) -> float:
    """Largest input size over the smallest; 0 when an input was empty."""
    sizes = [s.n for s in samples]
    smallest = min(sizes)
    return max(sizes) / smallest if smallest > 0 else 0.0


class ProbeRangeTooNarrow(Exception):
    """The inputs the operation saw were too alike to fit an exponent: rows it
    did not seed (visible to everyone) dwarf the rows it did. A limit of the
    probe, not a finding about the code, and never a pass."""

    def __init__(self, samples: List[MeasurementSample]):
        self.samples = samples
        sizes = sorted({s.n for s in samples})
        super().__init__(
            f"probe range too narrow: base {sizes[0]} rows, inputs {sizes} "
            f"span {probe_range(samples):.2f}x (need {MIN_PROBE_RANGE}x)"
        )


@dataclass(frozen=True)
class ScalabilityProfile:
    """Parameter bundle for a scalability assertion: the n values to probe,
    the metrics to measure, repetitions per n for noise smoothing, and
    optional per-metric threshold overrides."""

    n_values: List[int]
    metrics: List[ScalingMetric]
    repetitions: int = 3
    threshold_overrides: Dict[ScalingMetric, ScalabilityThreshold] = field(
        default_factory=dict
    )

    def threshold_for(self, metric: ScalingMetric) -> ScalabilityThreshold:
        return self.threshold_overrides.get(metric) or DEFAULT_THRESHOLDS[metric]

    @classmethod
    def default(
        cls,
        n_values: Optional[List[int]] = None,
        metrics: Optional[List[ScalingMetric]] = None,
        repetitions: int = 3,
    ) -> "ScalabilityProfile":
        return cls(
            n_values=n_values or [10, 25, 50, 100],
            metrics=metrics
            or [ScalingMetric.TIME, ScalingMetric.QUERY_COUNT, ScalingMetric.MEMORY],
            repetitions=repetitions,
        )


def assert_scaling_within_bounds(
    operation: Callable[[int], None],
    profile: ScalabilityProfile,
    metric: ScalingMetric,
    engine: Optional[Engine] = None,
    setup: Optional[Callable[[int], None]] = None,
    teardown: Optional[Callable[[int], None]] = None,
    size: Optional[Callable[[], int]] = None,
) -> ScalingResult:
    """Measure ``operation`` across the profile's n values and assert the
    fitted exponent stays within the metric's threshold.

    With ``size``, the fit is against the input sizes the operation really
    saw. If they span less than ``MIN_PROBE_RANGE``, n doubles (up to
    ``MAX_PROBE_N``) until they do; if they still don't, it raises
    ``ProbeRangeTooNarrow`` rather than pass on a flat probe.
    """
    asked = list(profile.n_values)

    def sample(n: int) -> MeasurementSample:
        return _sample_at(
            operation, n, metric, profile.repetitions, engine, setup, teardown, size
        )

    samples = collect_samples(
        operation,
        asked,
        metric,
        profile.repetitions,
        engine,
        setup=setup,
        teardown=teardown,
        size=size,
    )
    if size is not None:
        n = max(profile.n_values)
        while probe_range(samples) < MIN_PROBE_RANGE and n * 2 <= MAX_PROBE_N:
            n *= 2
            asked.append(n)
            samples.append(sample(n))
        if probe_range(samples) < MIN_PROBE_RANGE:
            raise ProbeRangeTooNarrow(samples)
    threshold = profile.threshold_for(metric)
    result = evaluate_scaling(samples, threshold)
    if not result.passed and is_scattered(result):
        result = evaluate_scaling([sample(n) for n in asked], threshold)
    if not result.passed:
        raise AssertionError(result.assertion_message())
    return result


# A failing fit below this R^2 is measured once more before it fails. A
# real regression fits a power law closely (a planted O(n^2) gives R^2 near
# 1); the scattered samples that once failed DB_Auth's session list read
# R^2 = 0.724.
RELIABLE_R_SQUARED = 0.9


def is_scattered(result: ScalingResult) -> bool:
    """A fit of three or more points too poor to read an exponent from."""
    return result.fit.point_count >= 3 and result.fit.r_squared < RELIABLE_R_SQUARED
