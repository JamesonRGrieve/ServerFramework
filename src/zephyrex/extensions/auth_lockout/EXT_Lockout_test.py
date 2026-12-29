# SPDX-License-Identifier: AGPL-3.0-or-later
"""Tests for the auth_lockout extension carve-out (Scope #2).

Covers:
- Canonical FailedLoginAttempt classes live at the extension path.
- Importing ``BLL_Lockout`` registers its hooks in ``BLL_Auth.lockout_slots``.
- Core's ``UserManager.login`` consults the per-user threshold via the hook
  (no direct FailedLoginAttempt access from core anymore).
- The IP-keyed in-memory ``LockoutTracker`` keeps working without the
  extension (always-on defense).
"""

import os
import uuid

os.environ.setdefault("JWT_SECRET", "x" * 32)
os.environ.setdefault("PYTEST_CURRENT_TEST", "auth_lockout_test")

import pytest
from fastapi import HTTPException, Response

from zephyrex.extensions.auth_lockout import BLL_Lockout
from zephyrex.extensions.auth_lockout.BLL_Lockout import (
    FailedLoginAttemptManager,
    FailedLoginAttemptModel,
)
from zephyrex.extensions.auth_lockout.EXT_Lockout import AuthLockoutExtension
from zephyrex.logic import BLL_Auth
from zephyrex.testing.factories import TEST_PASSWORD, create_user


class TestCanonicalClassLocation:
    def test_classes_live_in_extension(self):
        assert FailedLoginAttemptModel.Manager is FailedLoginAttemptManager
        assert FailedLoginAttemptManager._model is FailedLoginAttemptModel


class TestExtensionLifecycle:
    def setup_method(self):
        slots = BLL_Auth.lockout_slots.all()
        self._snapshot = {k: slot.provider for k, slot in slots.items()}
        for slot in slots.values():
            slot.clear()

    def teardown_method(self):
        slots = BLL_Auth.lockout_slots.all()
        for k, provider in self._snapshot.items():
            if provider is not None:
                slots[k].register(provider)

    def test_models_returns_failed_login_model(self):
        assert FailedLoginAttemptModel in AuthLockoutExtension.models


class TestImportRegistersHooks:
    def test_every_hook_is_the_bll_implementation(self):
        expected = {
            "assert_within_threshold": BLL_Lockout._assert_within_threshold,
            "record_failure": BLL_Lockout._record_failure,
            "manager_factory": BLL_Lockout._failed_logins_manager_factory,
        }
        for key, implementation in expected.items():
            assert (
                BLL_Auth.lockout_slots.all()[key].provider is implementation
            ), f"hook {key!r} is not the BLL_Lockout implementation"


def _signs_in(registry, user, password) -> int:
    """The status of a sign-in from an address of its own, so that only the
    account's own count can lock it."""
    try:
        BLL_Auth.UserManager.login(
            {"email": user.email, "password": password},
            ip_address=f"lockout-{uuid.uuid4().hex}",
            model_registry=registry,
            response=Response(),
        )
    except HTTPException as refused:
        return refused.status_code
    return 200


@pytest.mark.parametrize("extension, locks", [("auth_lockout", True), ("", False)])
def test_an_account_locks_where_the_extension_is_loaded(
    isolated_extension_server, extension, locks
):
    server = isolated_extension_server(extension)
    registry = server.app.state.model_registry
    assert registry.is_model_bound(FailedLoginAttemptModel) is locks
    user, other = create_user(server), create_user(server)
    assert _signs_in(registry, user, TEST_PASSWORD) == 200
    for _ in range(FailedLoginAttemptManager.MAX_FAILED_ATTEMPTS_PER_HOUR):
        assert _signs_in(registry, user, "Wrong-Lantern-42!") == 401
    assert _signs_in(registry, user, TEST_PASSWORD) == (429 if locks else 200)
    assert _signs_in(registry, other, TEST_PASSWORD) == 200


class TestIpKeyedLockoutAlwaysAvailable:
    """The ``LockoutTracker`` is in core and runs even without auth_lockout.
    The H-8 IP-keyed lockout must therefore be testable without the extension."""

    def setup_method(self):
        UserMgr = BLL_Auth.UserManager
        self.tracker = UserMgr._lockout_tracker
        self.tracker.clear("test-ip", "password_login")

    def teardown_method(self):
        self.tracker.clear("test-ip", "password_login")

    def test_record_failure_below_threshold_does_not_lock(self):
        for _ in range(self.tracker.policy.failures_per_window - 1):
            self.tracker.record_failure("test-ip", "password_login")
        assert self.tracker.is_locked("test-ip", "password_login") is False

    def test_record_failure_at_threshold_locks(self):
        for _ in range(self.tracker.policy.failures_per_window):
            self.tracker.record_failure("test-ip", "password_login")
        assert self.tracker.is_locked("test-ip", "password_login") is True

    def test_clear_releases_lockout(self):
        for _ in range(self.tracker.policy.failures_per_window):
            self.tracker.record_failure("test-ip", "password_login")
        self.tracker.clear("test-ip", "password_login")
        assert self.tracker.is_locked("test-ip", "password_login") is False
