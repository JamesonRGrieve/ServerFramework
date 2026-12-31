# SPDX-License-Identifier: AGPL-3.0-or-later
"""MHz-normalized efficiency ratchet.

Two entry points:

- ``ratchet(key, fn, tolerance=)`` — in-process timing + ratchet.
- ``ratchet_subprocess(key, script, tolerance=)`` — fresh process.

Default tolerance is 15% (CPU-bound). IO-bound benchmarks should pass
a higher tolerance (e.g. 0.50).

Two baseline files:

- ``.efficiency-baseline.json`` (tracked) holds only the ``scaling:``
  complexity exponents from :func:`ratchet_scaling`. They are dimensionless,
  so one value holds on every machine.
- ``.efficiency-baseline.local.json`` (gitignored) holds the wall-time
  floors from :func:`ratchet` and :func:`ratchet_subprocess`. MHz
  normalization does not make them portable (memory, disk and load still
  differ), so each machine ratchets against its own.
"""

from __future__ import annotations

import gc
import json
import math
import subprocess
import sys
import textwrap
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Iterator, Sequence, cast

_REPO_ROOT = Path(__file__).resolve().parents[3]
# Portable complexity exponents only: tracked.
BASELINE_FILE = _REPO_ROOT / ".efficiency-baseline.json"
# Machine-specific wall-time floors: gitignored, one per checkout.
LOCAL_BASELINE_FILE = _REPO_ROOT / ".efficiency-baseline.local.json"
SCALING_KEY_PREFIX = "scaling:"
DEFAULT_TOLERANCE = 0.15

# Absolute margin (in units of the complexity exponent) that a scaling ratchet
# tolerates before calling a regression. A genuine O(n) -> O(n log n) drift is
# ~+0.1–0.2 near these input sizes; O(n) -> O(n^2) is ~+1.0. 0.35 sits above
# timing noise yet well below a true order-of-growth regression.
DEFAULT_SCALING_MARGIN = 0.35

# Timed samples per input size; the fastest is kept. A single sample lets one
# scheduler preemption (routine under xdist) inflate a small-size timing and
# flatten the fitted exponent. The minimum is the least-noisy estimate of the
# work itself, since noise only ever adds time.
DEFAULT_SCALING_REPEATS = 5

# The same for the point ratchets: how often each is timed, fastest kept.
DEFAULT_REPEATS = 5
SUBPROCESS_REPEATS = 3

# A floor is the fastest value this machine ever gave, so the limit tightens
# while one busy moment can spoil a measurement. A value over the limit is
# measured this many more times, this far apart, and the best is judged: a
# real regression is slow in every round.
RETRY_ROUNDS = 2
RETRY_PAUSE_SECONDS = 5.0


@contextmanager
def gc_paused() -> Iterator[None]:
    """Hold the cyclic collector off, and leave it as it was."""
    was_enabled = gc.isenabled()
    gc.disable()
    try:
        yield
    finally:
        if was_enabled:
            gc.enable()


def _read_mhz() -> float:
    """CPU base frequency in MHz — stable across P-states and turbo.

    Live ``cpu MHz`` from ``/proc/cpuinfo`` swings 2.7–4.7 GHz with
    turbo and idle states, which amplifies variance instead of removing
    it. Base frequency is the constant normalizer: same within a machine
    (no run-to-run noise), different across machines (cross-hardware
    portability).
    """
    for path in (
        "/sys/devices/system/cpu/cpu0/cpufreq/base_frequency",
        "/sys/devices/system/cpu/cpu0/cpufreq/cpuinfo_max_freq",
    ):
        try:
            khz = int(Path(path).read_text().strip())
            return khz / 1000.0
        except (OSError, ValueError):
            continue
    return 3600.0


def _load(path: Path | None = None) -> dict[str, float]:
    """The baselines in ``path`` (the tracked file when omitted)."""
    path = BASELINE_FILE if path is None else path
    if path.exists():
        return cast("dict[str, float]", json.loads(path.read_text()))
    return {}


def _save(data: dict[str, float], path: Path | None = None) -> None:
    path = BASELINE_FILE if path is None else path
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")


def _over_limit(key: str, normalized: float, tolerance: float) -> bool:
    best = _load(LOCAL_BASELINE_FILE).get(key)
    return best is not None and normalized > best * (1.0 + tolerance)


def _judge(
    key: str, measure: Callable[[], tuple[float, float]], tolerance: float
) -> None:
    """Ratchet the best of ``measure()``'s ``(elapsed, mhz)``, measured again
    only while it is over the limit."""
    rounds = [measure()]
    while (
        _over_limit(key, min(e * m for e, m in rounds), tolerance)
        and len(rounds) <= RETRY_ROUNDS
    ):
        time.sleep(RETRY_PAUSE_SECONDS)
        rounds.append(measure())
    elapsed, mhz = min(rounds, key=lambda one: one[0] * one[1])
    values = [e * m for e, m in rounds]
    _check(key, elapsed * mhz, elapsed, mhz, tolerance, values)


def _check(
    key: str,
    normalized: float,
    elapsed: float,
    mhz: float,
    tolerance: float,
    rounds: Sequence[float] = (),
) -> None:
    if key.startswith(SCALING_KEY_PREFIX):
        raise ValueError(f"{key}: a wall-time key must not use the scaling prefix")
    baselines = _load(LOCAL_BASELINE_FILE)
    best = baselines.get(key)

    if best is None or normalized < best:
        baselines[key] = normalized
        _save(baselines, LOCAL_BASELINE_FILE)
        return

    limit = best * (1.0 + tolerance)
    assert normalized <= limit, (
        f"Efficiency regression: {key}\n"
        f"  Current:  {elapsed:.6f}s × {mhz:.0f} MHz = {normalized:.2f} MHz·s\n"
        f"  Baseline: {best:.2f} MHz·s (limit: {limit:.2f}, +{tolerance:.0%})\n"
        f"  Rounds:   {', '.join(f'{value:.2f}' for value in rounds or [normalized])}"
    )


def ratchet(
    key: str,
    fn: Callable[[], object],
    *,
    tolerance: float = DEFAULT_TOLERANCE,
    iterations: int = 1,
    repeats: int = DEFAULT_REPEATS,
) -> None:
    """Time *fn*, normalize by base MHz, ratchet.

    The time is this process's CPU time (every thread: a test client serves
    its requests on another one), and the fastest of ``repeats``: wall time
    also counts whatever else the machine is running. The cyclic collector is
    paused: one pass walks everything the process holds, which in a full test
    run is far more than ``fn`` made. ``fn`` must do the whole work each time
    it is called, not answer from a cache.

    For sub-millisecond operations, pass ``iterations`` > 1 to loop the
    function and divide, pushing the measurement above context-switch noise.
    """
    mhz = _read_mhz()

    def measure() -> tuple[float, float]:
        samples = []
        for _ in range(repeats):
            with gc_paused():
                start = time.process_time()
                for _ in range(iterations):
                    fn()
                samples.append((time.process_time() - start) / iterations)
        return min(samples), mhz

    _judge(key, measure, tolerance)


def ratchet_subprocess(
    key: str,
    script: str,
    *,
    tolerance: float = DEFAULT_TOLERANCE,
    timeout: float = 120,
    repeats: int = SUBPROCESS_REPEATS,
) -> None:
    """Run *script* in a fresh Python process, ``repeats`` times, and ratchet
    the fastest. The script sets ``_elapsed`` (CPU seconds, from
    ``time.process_time()``) and ``_mhz``."""
    wrapper = (
        textwrap.dedent("""\
        import time, json
        from zephyrex.lib.EfficiencyRatchet import _read_mhz
    """)
        + script
        + textwrap.dedent("""
        print(json.dumps({"elapsed": _elapsed, "mhz": _mhz}))
    """)
    )

    def measure() -> tuple[float, float]:
        runs = []
        for _ in range(repeats):
            result = subprocess.run(
                [sys.executable, "-c", wrapper],
                capture_output=True,
                text=True,
                timeout=timeout,
                cwd=str(_REPO_ROOT),
            )
            if result.returncode != 0:
                raise RuntimeError(f"Benchmark subprocess failed:\n{result.stderr}")
            data = json.loads(result.stdout.strip().splitlines()[-1])
            runs.append((data["elapsed"], data["mhz"]))
        return min(runs, key=lambda run: run[0] * run[1])

    _judge(key, measure, tolerance)


def _lstsq_slope(xs: Sequence[float], ys: Sequence[float]) -> float:
    """Least-squares slope of ys vs xs (the log-log complexity exponent).

    With ``xs = log(N)`` and ``ys = log(time)``, the slope estimates ``k`` in
    ``time ∝ N**k`` — i.e. the empirical big-O exponent (O(n)→~1, O(n·log n)→~1,
    O(n²)→~2). Requires ≥ 2 points with non-zero spread in ``xs``.
    """
    n = len(xs)
    if n < 2:
        raise ValueError("need at least two measurement points")
    mean_x = sum(xs) / n
    mean_y = sum(ys) / n
    denom = sum((x - mean_x) ** 2 for x in xs)
    if denom == 0.0:
        raise ValueError("all input sizes are identical — no scaling to fit")
    num = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys))
    return num / denom


def _check_scaling(key: str, exponent: float, margin: float) -> None:
    if not key.startswith(SCALING_KEY_PREFIX):
        raise ValueError(f"{key}: a tracked exponent key needs {SCALING_KEY_PREFIX!r}")
    baselines = _load()
    best = baselines.get(key)

    if best is None or exponent < best:
        baselines[key] = exponent
        _save(baselines)
        return

    limit = best + margin
    assert exponent <= limit, (
        f"Complexity regression: {key}\n"
        f"  Current exponent:  {exponent:.3f} (time ∝ N^{exponent:.2f})\n"
        f"  Baseline exponent: {best:.3f} (limit: {limit:.3f}, +{margin} margin)"
    )


def ratchet_scaling(
    key: str,
    run: Callable[[int], object],
    *,
    sizes: Sequence[int],
    margin: float = DEFAULT_SCALING_MARGIN,
    iterations: int = 1,
    repeats: int = DEFAULT_SCALING_REPEATS,
) -> None:
    """Ratchet the empirical big-O *exponent* of ``run`` across input ``sizes``.

    ``run(n)`` must perform the work for problem size ``n`` (build its own input;
    keep per-call fixed overhead small relative to the scaling work). We time it
    at each size, fit ``k`` in ``time ∝ N**k`` via a log-log least-squares slope,
    and ratchet ``k`` downward-only: it may improve but never regress past
    ``baseline + margin``. This catches an O(n)→O(n²) regression even when the
    absolute (wall-time) ratchet still passes because inputs are small.

    Choose ``sizes`` (≥3 recommended, geometrically spaced e.g. 100/200/400/800)
    large enough that the scaling work dominates timer noise; bump ``iterations``
    for fast inner work. Each size is timed ``repeats`` times and the fastest
    kept; the repeats are interleaved (every round times every size), so a
    stretch of contention on the core costs one sample of each size rather
    than every sample of one size. Pairs with :func:`ratchet` — use both on a
    hot, input-scaling function: one guards constant factor, one guards order
    of growth.
    """
    if len(sizes) < 2:
        raise ValueError("ratchet_scaling needs at least two sizes")
    mhz = _read_mhz()
    samples: dict[int, list[float]] = {n: [] for n in sizes}
    for _ in range(repeats):
        for n in sizes:
            # This thread's CPU time: wall time also counts every other
            # process competing for the core (the other xdist workers), and
            # process CPU time every other thread in this process.
            start = time.thread_time()
            for _ in range(iterations):
                run(n)
            samples[n].append((time.thread_time() - start) / iterations)
    xs = [math.log(n) for n in sizes]
    # Floor the normalized time so a sub-microsecond sample can't produce a
    # nonsense log; callers are told to size the work above noise regardless.
    ys = [math.log(max(min(samples[n]) * mhz, 1e-9)) for n in sizes]
    _check_scaling(f"{SCALING_KEY_PREFIX}{key}", _lstsq_slope(xs, ys), margin)
