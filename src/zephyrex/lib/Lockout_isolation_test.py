# SPDX-License-Identifier: AGPL-3.0-or-later
"""No test inherits another's login lockout.

Every test logs in from the same client address, and the lockout trackers
(UserManager's password login among them) are process-wide. Failures one
test records, or a lockout backend it wires over a mock client, would lock
out the next test on the worker, including a class-scoped fixture that logs
in before any function-scoped reset runs (the "JWT token missing" setup
errors). The tests here run in file order on one worker: the first leaves
state behind, the class after it checks it starts clean."""

from typing import Any, Iterator

import pytest

import zephyrex.lib.InboundSecurity as inbound
from zephyrex.lib.InboundSecurity import LockoutPolicy, LockoutTracker
from zephyrex.logic.BLL_Auth.user import UserManager

_FLOW = "password_login"
_ACTOR = "isolation-test-client"
_TRACKER = LockoutTracker(LockoutPolicy(failures_per_window=1))


class _LockedBackend:
    """A wired backend that says every key is locked, as a mock client's
    does."""

    def incr(self, key: str, window_seconds: int) -> int:
        return 1

    def lock(self, key: str, seconds: float) -> None:
        pass

    def locked_for(self, key: str) -> float | None:
        return 60.0

    def clear(self, *keys: str) -> None:
        pass


def test_a_test_leaves_lockout_state_behind() -> None:
    _TRACKER.record_failure(_ACTOR, _FLOW)
    for _ in range(UserManager._lockout_tracker.policy.failures_per_window):
        UserManager._lockout_tracker.record_failure(_ACTOR, _FLOW)
    assert _TRACKER.is_locked(_ACTOR, _FLOW)
    assert UserManager._lockout_tracker.is_locked(_ACTOR, _FLOW)
    # Left wired on purpose, as a test wiring Valkey over a mock would.
    inbound._lockout_backend = _LockedBackend()


@pytest.fixture(scope="class")
def state_seen_by_a_class_fixture() -> Iterator[dict[str, Any]]:
    yield {
        "backend": inbound._lockout_backend,
        "login_locked": UserManager._lockout_tracker.is_locked(_ACTOR, _FLOW),
        "tracker_locked": _TRACKER.is_locked(_ACTOR, _FLOW),
    }


class TestTheNextTestStartsClean:
    def test_a_class_fixture_sees_no_lockout(
        self, state_seen_by_a_class_fixture: dict[str, Any]
    ) -> None:
        assert state_seen_by_a_class_fixture == {
            "backend": None,
            "login_locked": False,
            "tracker_locked": False,
        }

    def test_nor_does_the_test(self) -> None:
        assert inbound._lockout_backend is None
        assert not UserManager._lockout_tracker.is_locked(_ACTOR, _FLOW)
