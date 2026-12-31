# SPDX-License-Identifier: AGPL-3.0-or-later
"""The Big-O probe the endpoint, BLL and DB test bases run over a list.

Each base seeds rows as a requester of the probe's own (a new user who
admins a new team), so rows other tests left behind stay out of the list,
and fits against the rows the list really returns. Some lists show every
user the same rows (extensions, a system entity's), and the tests of one
worker share a database: when it already holds too many for the probe's own
to matter, the probe runs on a new server with an empty database instead.
A list still too narrow to fit there (it returns nothing the probe seeded)
is skipped with that reason, never counted as a pass.
"""

from dataclasses import dataclass
from typing import Any, Callable, Optional

import pytest

from zephyrex.lib.Scalability import (
    MAX_PROBE_N,
    MIN_PROBE_RANGE,
    ProbeRangeTooNarrow,
    ScalabilityProfile,
    ScalingMetric,
    assert_scaling_within_bounds,
)


@dataclass(frozen=True)
class ListProbe:
    """One list on one server: ``seed(i)`` adds a row, ``list_rows()`` is
    what is measured, ``listed()`` is how many rows it returns."""

    seed: Callable[[int], None]
    listed: Callable[[], int]
    list_rows: Callable[[], object]
    engine: Optional[Any] = None


def is_crowded(present: int, profile: ScalabilityProfile) -> bool:
    """Whether ``present`` rows are too many for the most a probe seeds to
    spread its inputs over ``MIN_PROBE_RANGE``."""
    smallest = present + min(profile.n_values)
    seeded = max(profile.n_values)
    while seeded * 2 <= MAX_PROBE_N:
        seeded *= 2
    return present + seeded < MIN_PROBE_RANGE * smallest


def probe_list_scaling(
    request: pytest.FixtureRequest,
    server: Any,
    metric: ScalingMetric,
    profile: ScalabilityProfile,
    probe_on: Callable[[Any], ListProbe],
) -> None:
    """Run the probe ``probe_on(server)`` builds; on a crowded database, the
    one it builds on a new server with the same extensions instead."""
    if metric not in profile.metrics:
        pytest.skip(f"metric {metric.value} not enabled in scalability_profile")
    probe = probe_on(server)
    if not is_crowded(probe.listed(), profile):
        assert_list_scaling(metric, profile, probe)
        return
    # The new server is gone before the test instance's own clean-up runs:
    # give that back what it held for the shared one.
    held = vars(request.instance)
    before = dict(held)
    held["tracked_entities"] = {}
    try:
        extensions = server.app.state.model_registry.loaded_extension_names()
        fresh = request.getfixturevalue("isolated_extension_server")(
            ",".join(sorted(extensions))
        )
        assert_list_scaling(metric, profile, probe_on(fresh))
    finally:
        held.clear()
        held.update(before)


def assert_list_scaling(
    metric: ScalingMetric, profile: ScalabilityProfile, probe: ListProbe
) -> None:
    """Seed rows up to each n, and assert the list scales within ``profile``
    against the rows it returns."""
    seeded = 0

    def setup(target_n: int) -> None:
        nonlocal seeded
        while seeded < target_n:
            probe.seed(seeded)
            seeded += 1

    def operation(_n: int) -> None:
        probe.list_rows()

    try:
        assert_scaling_within_bounds(
            operation,
            profile,
            metric,
            engine=probe.engine,
            setup=setup,
            size=probe.listed,
        )
    except ProbeRangeTooNarrow as narrow:
        pytest.skip(str(narrow))
