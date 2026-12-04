# SPDX-License-Identifier: AGPL-3.0-or-later
"""zephyrex.run() gives uvicorn's worker health check more than its 5 s
default: a worker busy on CPU-heavy requests answered the supervisor's ping
late and was killed with every request it held (rpg-ai dev, 2026-12-04)."""

from typing import Any, Dict

import pytest
import uvicorn

import zephyrex


@pytest.fixture
def started(monkeypatch) -> Dict[str, Any]:
    seen: Dict[str, Any] = {}
    monkeypatch.setattr(uvicorn, "run", lambda *a, **kw: seen.update(kw))
    monkeypatch.delenv("UVICORN_TIMEOUT_WORKER_HEALTHCHECK", raising=False)
    return seen


def test_the_default_outlasts_a_busy_worker(started):
    zephyrex.run()
    assert (
        started["timeout_worker_healthcheck"]
        == zephyrex.WORKER_HEALTHCHECK_DEFAULT_SECONDS
    )
    assert started["timeout_worker_healthcheck"] > 5


def test_the_environment_sets_it(started, monkeypatch):
    monkeypatch.setenv("UVICORN_TIMEOUT_WORKER_HEALTHCHECK", "90")
    zephyrex.run()
    assert started["timeout_worker_healthcheck"] == 90


@pytest.mark.parametrize("raw", ["", "0", "-3", "soon"])
def test_a_value_that_is_not_a_positive_number_keeps_the_default(
    started, monkeypatch, raw
):
    monkeypatch.setenv("UVICORN_TIMEOUT_WORKER_HEALTHCHECK", raw)
    zephyrex.run()
    assert (
        started["timeout_worker_healthcheck"]
        == zephyrex.WORKER_HEALTHCHECK_DEFAULT_SECONDS
    )


def test_an_explicit_argument_wins(started, monkeypatch):
    monkeypatch.setenv("UVICORN_TIMEOUT_WORKER_HEALTHCHECK", "90")
    zephyrex.run(timeout_worker_healthcheck=60)
    assert started["timeout_worker_healthcheck"] == 60
