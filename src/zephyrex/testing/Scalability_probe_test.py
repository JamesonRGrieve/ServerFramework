# SPDX-License-Identifier: AGPL-3.0-or-later
"""A list probe on a crowded database runs on a new server, not not at all."""

from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from zephyrex.lib.Scalability import (
    ScalabilityProfile,
    ScalabilityThreshold,
    ScalingMetric,
)
from zephyrex.testing.scalability import ListProbe, is_crowded, probe_list_scaling

# Time, with room for a loaded machine: what is under test is which server
# the probe runs on.
_PROFILE = ScalabilityProfile(
    n_values=[3, 8, 20],
    metrics=[ScalingMetric.TIME],
    repetitions=1,
    threshold_overrides={
        ScalingMetric.TIME: ScalabilityThreshold(
            metric=ScalingMetric.TIME, expected_exponent=1.0, max_exponent=50.0
        ),
    },
)


class _Server:
    """A database with ``rows`` everyone sees; ``visible=False`` hides the
    ones a probe adds."""

    def __init__(self, rows: int, visible: bool = True):
        self.rows = rows
        self.visible = visible
        self.seeded = 0
        registry = SimpleNamespace(loaded_extension_names=lambda: {"b", "a"})
        self.app = SimpleNamespace(state=SimpleNamespace(model_registry=registry))

    def listed(self) -> int:
        return self.rows + (self.seeded if self.visible else 0)


class _Case:
    """A base test's instance, with the state its clean-up reads."""

    def __init__(self) -> None:
        self.tracked_entities: Dict[str, Any] = {"mine": 1}
        self.server: Any = "shared"

    def probe_on(self, server: _Server) -> ListProbe:
        self.server = server

        def seed(index: int) -> None:
            server.seeded += 1
            self.tracked_entities[f"seed_{index}"] = index

        return ListProbe(
            seed=seed,
            listed=server.listed,
            list_rows=lambda: list(range(server.listed())),
        )


def _run(server: _Server, fresh: _Server) -> "tuple[_Case, List[str]]":
    case = _Case()
    asked: List[str] = []

    def build(extensions: str) -> _Server:
        asked.append(extensions)
        return fresh

    request: Any = SimpleNamespace(
        instance=case,
        getfixturevalue={"isolated_extension_server": build}.__getitem__,
    )
    probe_list_scaling(request, server, ScalingMetric.TIME, _PROFILE, case.probe_on)
    return case, asked


@pytest.mark.parametrize(
    "present, crowded",
    [(0, False), (75, False), (76, True), (1000, True)],
)
def test_crowded_is_when_no_seeding_can_widen_the_probe(present, crowded):
    # From 3 rows seeded to 160 (20, doubled while under 200): 75 + 160 is
    # over 3 * (75 + 3), and 76 + 160 is not.
    assert is_crowded(present, _PROFILE) is crowded


def test_a_database_with_room_is_probed_as_it_is():
    server, fresh = _Server(rows=5), _Server(rows=0)
    case, asked = _run(server, fresh)
    assert asked == []
    assert server.seeded >= 20
    assert case.server is server


def test_a_crowded_database_is_left_alone_and_a_new_one_probed():
    server, fresh = _Server(rows=700), _Server(rows=0)
    case, asked = _run(server, fresh)
    assert asked == ["a,b"]
    assert server.seeded == 0
    assert fresh.seeded == 20
    # The clean-up that follows knows only the shared server's rows.
    assert case.server is server
    assert case.tracked_entities == {"mine": 1}


def test_a_list_that_shows_none_of_the_probes_rows_is_still_skipped():
    with pytest.raises(pytest.skip.Exception, match="probe range too narrow"):
        _run(_Server(rows=700), _Server(rows=1, visible=False))
