# SPDX-License-Identifier: AGPL-3.0-or-later
"""The Big-O probe the endpoint, BLL and DB test bases run over a list.

Each base seeds rows as a requester of the probe's own (a new user who
admins a new team), so rows other tests left behind stay out of the list,
and fits against the rows the list really returns. When rows every user
sees keep the probe too narrow to fit, it is skipped with that reason,
never counted as a pass.
"""

from typing import Any, Callable, Optional

import pytest

from zephyrex.lib.Scalability import (
    ProbeRangeTooNarrow,
    ScalabilityProfile,
    ScalingMetric,
    assert_scaling_within_bounds,
)


def assert_list_scaling(
    metric: ScalingMetric,
    profile: ScalabilityProfile,
    *,
    seed: Callable[[int], None],
    listed: Callable[[], int],
    list_rows: Callable[[], object],
    engine: Optional[Any] = None,
) -> None:
    """Seed rows with ``seed(i)`` up to each n, and assert ``list_rows()``
    scales within ``profile`` against ``listed()``, the rows it returns."""
    if metric not in profile.metrics:
        pytest.skip(f"metric {metric.value} not enabled in scalability_profile")
    seeded = 0

    def setup(target_n: int) -> None:
        nonlocal seeded
        while seeded < target_n:
            seed(seeded)
            seeded += 1

    def operation(_n: int) -> None:
        list_rows()

    try:
        assert_scaling_within_bounds(
            operation,
            profile,
            metric,
            engine=engine,
            setup=setup,
            size=listed,
        )
    except ProbeRangeTooNarrow as narrow:
        pytest.skip(str(narrow))
