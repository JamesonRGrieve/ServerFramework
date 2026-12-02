# SPDX-License-Identifier: AGPL-3.0-or-later
"""zephyrex.run() keeps idle connections open longer than the proxy in front
does: at uvicorn's 5 s default the server closes a socket the proxy is
reusing, and the proxy answers the request with ECONNRESET (rpg-ai on CT
7103, 2026-11-27)."""

from typing import Any, Dict

import pytest
import uvicorn

import zephyrex


@pytest.fixture
def started(monkeypatch) -> Dict[str, Any]:
    seen: Dict[str, Any] = {}
    monkeypatch.setattr(uvicorn, "run", lambda *a, **kw: seen.update(kw))
    monkeypatch.delenv("UVICORN_TIMEOUT_KEEP_ALIVE", raising=False)
    return seen


def test_the_default_outlasts_common_proxy_idle_timeouts(started):
    zephyrex.run()
    assert started["timeout_keep_alive"] == zephyrex.KEEP_ALIVE_DEFAULT_SECONDS
    assert started["timeout_keep_alive"] > 60


def test_the_environment_sets_it(started, monkeypatch):
    monkeypatch.setenv("UVICORN_TIMEOUT_KEEP_ALIVE", "120")
    zephyrex.run()
    assert started["timeout_keep_alive"] == 120


@pytest.mark.parametrize("raw", ["", "0", "-3", "soon"])
def test_a_value_that_is_not_a_positive_number_keeps_the_default(
    started, monkeypatch, raw
):
    monkeypatch.setenv("UVICORN_TIMEOUT_KEEP_ALIVE", raw)
    zephyrex.run()
    assert started["timeout_keep_alive"] == zephyrex.KEEP_ALIVE_DEFAULT_SECONDS


def test_an_explicit_argument_wins(started, monkeypatch):
    monkeypatch.setenv("UVICORN_TIMEOUT_KEEP_ALIVE", "120")
    zephyrex.run(timeout_keep_alive=9)
    assert started["timeout_keep_alive"] == 9
