# SPDX-License-Identifier: AGPL-3.0-or-later
"""Lockout state shared by every worker gives an actor the policy's
budget once, not once per worker.

Regression: ``LockoutTracker`` kept its failures in a per-process dict, so
with N uvicorn workers an attacker spreading guesses across them got N
times the MFA (and login, and RADIUS) brute-force budget. Each worker's
tracker is modelled here by its own ``LockoutTracker`` instance; both see
one shared backend, the way every worker sees one Valkey."""

import time
from collections import defaultdict
from typing import Iterator

import pytest

import zephyrex.lib.InboundSecurity as inbound
from zephyrex.lib.InboundSecurity import LockoutPolicy, LockoutTracker

POLICY = LockoutPolicy(failures_per_window=4, window_seconds=60, lockout_seconds=30)
FLOW = "mfa_verify"


class SharedBackend:
    """One store for every tracker, as Valkey is for every worker."""

    def __init__(self) -> None:
        self.failures: dict[str, list[float]] = defaultdict(list)
        self.until: dict[str, float] = {}

    def incr(self, key: str, window_seconds: int) -> int:
        now = time.monotonic()
        kept = [t for t in self.failures[key] if t > now - window_seconds]
        kept.append(now)
        self.failures[key] = kept
        return len(kept)

    def lock(self, key: str, seconds: float) -> None:
        self.until[key] = time.monotonic() + seconds

    def locked_for(self, key: str) -> float | None:
        left = self.until.get(key, 0) - time.monotonic()
        return left if left > 0 else None

    def clear(self, *keys: str) -> None:
        for key in keys:
            self.failures.pop(key, None)
            self.until.pop(key, None)


class DownBackend(SharedBackend):
    def incr(self, key: str, window_seconds: int) -> int:
        raise ConnectionError("valkey down")

    def lock(self, key: str, seconds: float) -> None:
        raise ConnectionError("valkey down")

    def locked_for(self, key: str) -> float | None:
        raise ConnectionError("valkey down")

    def clear(self, *keys: str) -> None:
        raise ConnectionError("valkey down")


@pytest.fixture
def shared(monkeypatch: pytest.MonkeyPatch) -> Iterator[SharedBackend]:
    backend = SharedBackend()
    monkeypatch.setattr(inbound, "_lockout_backend", backend, raising=False)
    yield backend


def test_two_workers_share_one_budget(shared: SharedBackend) -> None:
    worker_1, worker_2 = LockoutTracker(POLICY), LockoutTracker(POLICY)
    for _ in range(POLICY.failures_per_window // 2):
        worker_1.record_failure("user-1", FLOW)
        worker_2.record_failure("user-1", FLOW)
    assert worker_1.is_locked("user-1", FLOW)
    assert worker_2.is_locked("user-1", FLOW)
    assert not worker_1.is_locked("user-2", FLOW)


def test_a_success_on_one_worker_clears_every_worker(shared: SharedBackend) -> None:
    worker_1, worker_2 = LockoutTracker(POLICY), LockoutTracker(POLICY)
    for _ in range(POLICY.failures_per_window - 1):
        worker_1.record_failure("user-1", FLOW)
    # The success lands on the other worker; worker_1's count must reset
    # too, or its next failure would trip the lockout.
    worker_2.clear("user-1", FLOW)
    worker_1.record_failure("user-1", FLOW)
    assert not worker_1.is_locked("user-1", FLOW)
    assert not worker_2.is_locked("user-1", FLOW)


def test_a_shared_backend_that_is_down_still_locks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(inbound, "_lockout_backend", DownBackend(), raising=False)
    worker = LockoutTracker(POLICY)
    for _ in range(POLICY.failures_per_window):
        worker.record_failure("user-1", FLOW)
    assert worker.is_locked("user-1", FLOW)
    remaining = worker.remaining_lockout_seconds("user-1", FLOW)
    assert remaining is not None and 0 < remaining <= POLICY.lockout_seconds


def test_without_a_shared_backend_each_tracker_keeps_its_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(inbound, "_lockout_backend", None, raising=False)
    worker_1, worker_2 = LockoutTracker(POLICY), LockoutTracker(POLICY)
    for _ in range(POLICY.failures_per_window):
        worker_1.record_failure("user-1", FLOW)
    assert worker_1.is_locked("user-1", FLOW)
    assert not worker_2.is_locked("user-1", FLOW)
