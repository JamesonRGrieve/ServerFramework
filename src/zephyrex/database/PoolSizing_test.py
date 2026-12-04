# SPDX-License-Identifier: AGPL-3.0-or-later
"""Pools are sized from the database server's limit and the worker count:
fixed 20 + 30 pools x 2 engines x 8 workers asked for 800 connections of
PostgreSQL's 100, and new ones were refused (rpg-ai dev, 2026-12-04)."""

from __future__ import annotations

import pytest

from zephyrex.database.PoolSizing import plan_pools


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for name in (
        "DATABASE_POOL_SIZE",
        "DATABASE_POOL_MAX_OVERFLOW",
        "DATABASE_POOL_SHARE",
        "DATABASE_MAX_CONNECTIONS",
    ):
        monkeypatch.delenv(name, raising=False)


@pytest.mark.parametrize("workers", [1, 2, 6, 8, 16])
def test_the_pools_fit_the_server(workers):
    plan = plan_pools(97, workers)
    assert plan.peak <= 97
    assert plan.pool_size >= 1 and plan.max_overflow >= 1


def test_one_worker_on_a_big_server_keeps_the_old_ceiling():
    plan = plan_pools(1000, 1)
    assert (plan.pool_size, plan.max_overflow) == (20, 30)


def test_an_unreadable_limit_assumes_the_default_100():
    plan = plan_pools(None, 8)
    assert plan.available == 100 and plan.peak <= 100


def test_explicit_sizes_win_and_are_reported_as_such(monkeypatch):
    monkeypatch.setenv("DATABASE_POOL_SIZE", "20")
    monkeypatch.setenv("DATABASE_POOL_MAX_OVERFLOW", "30")
    plan = plan_pools(97, 8)
    assert (plan.pool_size, plan.max_overflow, plan.explicit) == (20, 30, True)
    assert plan.peak > 97  # size_pools warns about exactly this


def test_the_share_leaves_room_for_other_clients(monkeypatch):
    monkeypatch.setenv("DATABASE_POOL_SHARE", "0.5")
    assert plan_pools(200, 2).peak <= 100
