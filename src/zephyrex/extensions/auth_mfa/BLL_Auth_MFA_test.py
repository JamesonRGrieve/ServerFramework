# SPDX-License-Identifier: AGPL-3.0-or-later
from datetime import datetime

import pytest
from zephyrex.testing.fake import lazy_faker
from fastapi import HTTPException

from zephyrex.AbstractTest import ParentEntity
from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.auth_mfa.BLL_Auth_MFA import (
    MultifactorMethodManager,
    MultifactorMethodModel,
    MultifactorMethodType,
    MultifactorRecoveryCodeManager,
)
from zephyrex.extensions.auth_mfa.EXT_Auth_MFA import EXT_Auth_MFA
from zephyrex.lib.Environment import env
from zephyrex.logic.AbstractBLLTest import AbstractBLLTest

# Initialize faker
faker = lazy_faker()


class TestMultifactorMethodManager(AbstractBLLTest, ExtensionServerMixin):
    class_under_test = MultifactorMethodManager
    extension_class = EXT_Auth_MFA

    create_fields = {
        "method_type": MultifactorMethodType.TOTP,
        "identifier": None,  # Not required for TOTP
        "is_primary": False,
        "always_ask": False,
    }
    # is_enabled is not client-updatable (disable is the code-gated route).
    update_fields = {
        "is_primary": True,
        "always_ask": True,
    }
    unique_fields: list[str] = (
        []
    )  # No unique fields for MFA methods  # type: ignore[var-annotated]
    # No parent user: a method always belongs to its caller (user_id
    # defaults to the requester and any other owner is refused).

    @pytest.mark.parametrize(
        "method_type, identifier",
        [
            (MultifactorMethodType.EMAIL, "test@example.com"),
            (MultifactorMethodType.SMS, "+1234567890"),
        ],
    )
    def test_an_undelivered_method_is_refused_at_enrolment(
        self, admin_a, model_registry, method_type, identifier
    ):
        """Nothing sends an email or SMS code yet: a method of either kind
        could never be verified, so it is not enrolled."""
        manager = self.class_under_test(
            requester_id=admin_a.id, model_registry=model_registry
        )
        with pytest.raises(HTTPException) as refused:
            manager.create(
                user_id=admin_a.id, method_type=method_type, identifier=identifier
            )
        assert refused.value.status_code == 422
        assert "totp" in str(refused.value.detail)
        assert manager.list(user_id=admin_a.id, method_type=method_type) == []

    def test_create_sms_mfa_without_identifier_fails(self):
        """An SMS or email method names where its code goes."""
        with pytest.raises(ValueError) as exc_info:
            MultifactorMethodModel.Create(
                method_type=MultifactorMethodType.SMS, identifier=None
            )
        assert "Identifier is required" in str(exc_info.value)

    def test_generate_totp_secret(self, admin_a, model_registry):
        """Test generating a TOTP secret"""
        manager = self.class_under_test(
            requester_id=admin_a.id, model_registry=model_registry
        )
        secret = manager.generate_totp_secret()

        assert secret is not None
        assert isinstance(secret, str)
        assert len(secret) > 0

    def test_client_supplied_totp_secret_rejected_for_non_root(
        self, admin_a, model_registry
    ):
        """M-4 — a non-ROOT caller cannot inject a totp_secret. Even if a
        future router-config drift re-allows the field on the Create
        schema, the manager-level guard refuses it."""
        from fastapi import HTTPException

        manager = self.class_under_test(
            requester_id=admin_a.id, model_registry=model_registry
        )
        with pytest.raises(HTTPException) as exc_info:
            manager.create(
                user_id=admin_a.id,
                method_type=MultifactorMethodType.TOTP,
                totp_secret="ATTACKER-SUPPLIED-SEED",
            )
        assert exc_info.value.status_code == 400

    def test_client_supplied_totp_secret_via_update_rejected_for_non_root(
        self, admin_a, model_registry
    ):
        """M-4 — totp_secret cannot be rotated via update from a non-ROOT
        caller; the user must delete + create."""
        from fastapi import HTTPException

        manager = self.class_under_test(
            requester_id=admin_a.id, model_registry=model_registry
        )
        method = manager.create(
            user_id=admin_a.id,
            method_type=MultifactorMethodType.TOTP,
        )
        with pytest.raises(HTTPException) as exc_info:
            manager.update(method.id, totp_secret="ROTATED-ATTACKER-SEED")
        assert exc_info.value.status_code == 400

    def test_verify_totp_code(self, admin_a, model_registry):
        """Test verifying a TOTP code"""
        manager = self.class_under_test(
            requester_id=admin_a.id, model_registry=model_registry
        )
        secret = manager.generate_totp_secret()

        # Generate a TOTP code for testing
        try:
            import pyotp

            totp = pyotp.TOTP(secret)
            code = totp.now()

            # Verify the code
            is_valid = manager.verify_totp_code(secret, code)
            assert is_valid is True

            # Test invalid code
            is_invalid = manager.verify_totp_code(secret, "000000")
            assert is_invalid is False
        except ImportError:
            pytest.skip("pyotp library not available")

    def test_send_mfa_code_not_implemented(self, admin_a, team_a, model_registry):
        """Test sending MFA code (should raise not implemented error)"""
        manager = self.class_under_test(
            requester_id=admin_a.id, model_registry=model_registry
        )
        # An email method stored before enrolment refused them.
        mfa_method = MultifactorMethodModel.DB(model_registry.DB.manager.Base).create(
            requester_id=env("ROOT_ID"),
            model_registry=model_registry,
            user_id=admin_a.id,
            method_type=MultifactorMethodType.EMAIL,
            identifier="test@example.com",
            return_type="dto",
            override_dto=MultifactorMethodModel,
        )

        # Test sending code (should raise HTTPException for not implemented)
        with pytest.raises(HTTPException) as exc_info:
            manager.send_mfa_code(mfa_method.id)

        # Verify it's the expected "not implemented" error
        assert exc_info.value.status_code == 501
        assert "Email MFA not yet implemented" in str(exc_info.value.detail)

    def test_verify_mfa_code_totp(self, admin_a, team_a, model_registry):
        """Test verifying MFA code for TOTP method"""
        try:
            import pyotp
        except ImportError:
            pytest.skip("pyotp library not available")

        manager = self.class_under_test(
            requester_id=admin_a.id, model_registry=model_registry
        )
        # Create TOTP method
        mfa_method = manager.create(
            user_id=admin_a.id,
            method_type=MultifactorMethodType.TOTP,
        )

        # Generate valid code; ``totp_secret`` is encrypted-at-rest so
        # the test must decrypt before handing to ``pyotp.TOTP``.
        from zephyrex.lib.SecretEncryption import decrypt_secret

        totp = pyotp.TOTP(decrypt_secret(mfa_method.totp_secret))
        code = totp.now()

        # Verify valid code
        is_valid = manager.verify_mfa_code(mfa_method.id, code)
        assert is_valid is True

        # Verify invalid code
        is_invalid = manager.verify_mfa_code(mfa_method.id, "000000")
        assert is_invalid is False

    def _enrolled_totp(self, manager):
        """A TOTP method taken through enrolment: provisioned, then verified
        with a code from the provisioning secret."""
        import pyotp

        method = manager.create(method_type=MultifactorMethodType.TOTP)
        provisioning = manager.totp_provisioning_route(method.id)
        assert manager.verify_mfa_code(
            method.id, pyotp.TOTP(provisioning["secret"]).now()
        )
        return method, provisioning

    def test_the_totp_issuer_is_the_configured_name_else_the_app_name(
        self, admin_a, model_registry, set_env
    ):
        """Authenticator apps file the seed under MFA_ISSUER_NAME, or the
        app's APP_NAME where none is set (it defaulted to a stale brand)."""
        pytest.importorskip("pyotp")
        from urllib.parse import parse_qs, urlsplit

        manager = self.class_under_test(
            requester_id=admin_a.id, model_registry=model_registry
        )

        def issuer() -> str:
            uri = self._enrolled_totp(manager)[1]["provisioning_uri"]
            return str(parse_qs(urlsplit(uri).query)["issuer"][0])

        set_env("MFA_ISSUER_NAME", "")
        set_env("APP_NAME", "Acme Portal")
        assert issuer() == "Acme Portal"
        set_env("MFA_ISSUER_NAME", "Acme SSO")
        assert issuer() == "Acme SSO"

    def test_totp_enrolment_provisions_then_locks_the_seed(
        self, admin_a, model_registry
    ):
        pytest.importorskip("pyotp")
        manager = self.class_under_test(
            requester_id=admin_a.id, model_registry=model_registry
        )
        method, provisioning = self._enrolled_totp(manager)

        assert provisioning["provisioning_uri"].startswith("otpauth://totp/")
        assert f"secret={provisioning['secret']}" in provisioning["provisioning_uri"]
        enrolled = manager.get(id=method.id)
        assert enrolled.verification is True
        assert enrolled.last_used is not None
        with pytest.raises(HTTPException) as exc:
            manager.totp_provisioning_route(method.id)
        assert exc.value.status_code == 409

    def test_method_is_bound_to_its_caller(self, admin_a, admin_b, model_registry):
        manager = self.class_under_test(
            requester_id=admin_a.id, model_registry=model_registry
        )
        assert manager.create(method_type=MultifactorMethodType.TOTP).user_id == (
            admin_a.id
        )
        with pytest.raises(HTTPException) as exc:
            manager.create(user_id=admin_b.id, method_type=MultifactorMethodType.TOTP)
        assert exc.value.status_code == 403

    def test_disabling_a_verified_method_needs_a_code(self, admin_a, model_registry):
        pytest.importorskip("pyotp")
        manager = self.class_under_test(
            requester_id=admin_a.id, model_registry=model_registry
        )
        method, _ = self._enrolled_totp(manager)
        recovery = manager.generate_recovery_codes_route(method.id, {"count": 2})

        for body in ({}, {"code": "WRONG-CODE0"}):
            with pytest.raises(HTTPException) as exc:
                manager.disable_route(method.id, body)
            assert exc.value.status_code == 403
        assert manager.get(id=method.id).is_enabled is True

        assert manager.disable_route(method.id, {"code": recovery[0]}) == {
            "disabled": True
        }
        assert manager.get(id=method.id).is_enabled is False

    def test_deleting_a_verified_method_needs_a_code_and_drops_its_codes(
        self, admin_a, model_registry
    ):
        pytest.importorskip("pyotp")
        manager = self.class_under_test(
            requester_id=admin_a.id, model_registry=model_registry
        )
        method, _ = self._enrolled_totp(manager)
        recovery = manager.generate_recovery_codes_route(method.id, {"count": 3})

        with pytest.raises(HTTPException) as exc:
            manager.delete_route(method.id, {})
        assert exc.value.status_code == 403

        manager.delete_route(method.id, {"code": recovery[0]})
        with pytest.raises(HTTPException) as exc:
            manager.get(id=method.id)
        assert exc.value.status_code == 404
        assert (
            manager.recovery_codes.list(multifactor_method_id=method.id, is_used=False)
            == []
        )

    def test_an_abandoned_enrolment_deletes_without_a_code(
        self, admin_a, model_registry
    ):
        manager = self.class_under_test(
            requester_id=admin_a.id, model_registry=model_registry
        )
        method = manager.create(method_type=MultifactorMethodType.TOTP)
        manager.delete_route(method.id, {})
        with pytest.raises(HTTPException) as exc:
            manager.get(id=method.id)
        assert exc.value.status_code == 404

    def test_regenerating_recovery_codes_retires_the_old_set(
        self, admin_a, model_registry
    ):
        manager = self.class_under_test(
            requester_id=admin_a.id, model_registry=model_registry
        )
        method = manager.create(method_type=MultifactorMethodType.TOTP)
        old = manager.generate_recovery_codes_route(method.id, {"count": 2})
        new = manager.generate_recovery_codes_route(method.id, {"count": 2})

        codes = manager.recovery_codes
        assert codes.verify_recovery_code(method.id, old[0]) is False
        assert codes.verify_recovery_code(method.id, new[0]) is True

    def test_update_primary_mfa_method(self, admin_a, team_a, model_registry):
        """Test updating primary MFA method"""
        manager = self.class_under_test(
            requester_id=admin_a.id, model_registry=model_registry
        )
        # Create two MFA methods
        method1 = manager.create(
            user_id=admin_a.id,
            method_type=MultifactorMethodType.TOTP,
            is_primary=True,
        )
        method2 = manager.create(
            user_id=admin_a.id,
            method_type=MultifactorMethodType.TOTP,
            is_primary=True,  # This should remove primary from method1
        )

        # Check that method1 is no longer primary
        updated_method1 = manager.get(id=method1.id)
        assert updated_method1.is_primary is False

        # Check that method2 is primary
        assert method2.is_primary is True


class TestMultifactorRecoveryCodeManager(AbstractBLLTest, ExtensionServerMixin):
    class_under_test = MultifactorRecoveryCodeManager
    extension_class = EXT_Auth_MFA

    create_fields = {
        "multifactor_method_id": None,  # Will be set by parent entity
        "created_ip": faker.ipv4(),
        "code_hash": "dummy_hash",
        "code_salt": "dummy_salt",
    }
    update_fields = {
        "is_used": True,
        "used_at": datetime.now(),
    }
    unique_fields: list[str] = (
        []
    )  # No unique fields for recovery codes  # type: ignore[var-annotated]
    parent_entities = [
        ParentEntity(
            name="mfa_method",
            foreign_key="multifactor_method_id",
            test_class=TestMultifactorMethodManager,
        ),
    ]

    def test_generate_recovery_codes(self, admin_a, team_a, model_registry):
        """Test generating recovery codes for an MFA method"""
        # First create an MFA method
        mfa_manager = MultifactorMethodManager(
            requester_id=admin_a.id, model_registry=model_registry
        )
        mfa_method = mfa_manager.create(
            user_id=admin_a.id,
            method_type=MultifactorMethodType.TOTP,
        )

        # Generate recovery codes
        manager = MultifactorRecoveryCodeManager(
            requester_id=admin_a.id, model_registry=model_registry
        )
        codes = manager.generate_recovery_codes(mfa_method.id, count=5)

        assert codes is not None
        assert len(codes) == 5
        assert all(isinstance(code, str) for code in codes)
        assert all("-" in code for code in codes)  # Codes should have dashes
        assert all(len(code) == 11 for code in codes)  # XXXXX-XXXXX format

    def test_verify_recovery_code(self, admin_a, team_a, model_registry):
        """Test verifying a recovery code"""
        # Create MFA method
        mfa_manager = MultifactorMethodManager(
            requester_id=admin_a.id, model_registry=model_registry
        )
        mfa_method = mfa_manager.create(
            user_id=admin_a.id,
            method_type=MultifactorMethodType.TOTP,
        )

        # Generate and verify recovery codes
        manager = MultifactorRecoveryCodeManager(
            requester_id=admin_a.id, model_registry=model_registry
        )
        codes = manager.generate_recovery_codes(mfa_method.id, count=3)
        test_code = codes[0]

        # Verify the code
        is_valid = manager.verify_recovery_code(mfa_method.id, test_code)
        assert is_valid is True

        # Test code should now be marked as used
        is_used_again = manager.verify_recovery_code(mfa_method.id, test_code)
        assert is_used_again is False

        # Test invalid code
        is_invalid = manager.verify_recovery_code(mfa_method.id, "INVALID-CODE")
        assert is_invalid is False

    def test_recovery_code_persistence(self, admin_a, team_a, model_registry):
        """Test that recovery codes are properly persisted"""
        # Create MFA method
        mfa_manager = MultifactorMethodManager(
            requester_id=admin_a.id, model_registry=model_registry
        )
        mfa_method = mfa_manager.create(
            user_id=admin_a.id,
            method_type=MultifactorMethodType.TOTP,
        )

        # Generate recovery codes
        manager = MultifactorRecoveryCodeManager(
            requester_id=admin_a.id, model_registry=model_registry
        )
        codes = manager.generate_recovery_codes(mfa_method.id, count=2)

        # List recovery codes for the method
        recovery_codes = manager.list(multifactor_method_id=mfa_method.id)

        assert len(recovery_codes) == 2
        assert all(not rc.is_used for rc in recovery_codes)

    # ------------------------------------------------------------------
    # Security: explicit-deny / negative-path MFA tests.
    # ------------------------------------------------------------------

    @pytest.mark.security
    @pytest.mark.mfa
    def test_recovery_code_one_time_use(self, admin_a, model_registry):
        """A recovery code accepted once must be rejected on replay."""
        mfa_manager = MultifactorMethodManager(
            requester_id=admin_a.id, model_registry=model_registry
        )
        mfa_method = mfa_manager.create(
            user_id=admin_a.id,
            method_type=MultifactorMethodType.TOTP,
        )
        rec_manager = MultifactorRecoveryCodeManager(
            requester_id=admin_a.id, model_registry=model_registry
        )
        codes = rec_manager.generate_recovery_codes(mfa_method.id, count=2)
        # Hard-fail (not skip) if no cleartext codes come back — returning the
        # cleartext once IS the contract this one-time-use test guards.
        assert (
            isinstance(codes, list) and codes
        ), "generate_recovery_codes must return a non-empty list of cleartext codes"
        first_code = codes[0]

        # First use must succeed.
        assert rec_manager.verify_recovery_code(mfa_method.id, first_code) is True

        # Replay must fail.
        replay = rec_manager.verify_recovery_code(mfa_method.id, first_code)
        assert replay is False, (
            "Recovery code accepted on replay; one-time-use flag is not "
            "enforced by MultifactorRecoveryCodeManager.verify_recovery_code."
        )

    @pytest.mark.security
    @pytest.mark.mfa
    def test_recovery_code_high_entropy(self, admin_a, model_registry):
        """Recovery codes must be high-entropy and unique across a sample."""
        mfa_manager = MultifactorMethodManager(
            requester_id=admin_a.id, model_registry=model_registry
        )
        mfa_method = mfa_manager.create(
            user_id=admin_a.id,
            method_type=MultifactorMethodType.TOTP,
        )
        rec_manager = MultifactorRecoveryCodeManager(
            requester_id=admin_a.id, model_registry=model_registry
        )
        seen = set()
        for _ in range(20):
            batch = rec_manager.generate_recovery_codes(mfa_method.id, count=5)
            assert (
                isinstance(batch, list) and batch
            ), "generate_recovery_codes must return a non-empty list of cleartext codes"
            for code in batch:
                assert code not in seen, "Duplicate recovery code in 100-sample batch"
                assert len(code) >= 10, f"Recovery code too short: {len(code)}"
                seen.add(code)

    @pytest.mark.security
    @pytest.mark.mfa
    def test_totp_replay_rejected(self, admin_a, model_registry):
        """A valid TOTP code must NOT verify a second time within the same window.

        Backed by the class-level ``_USED_TOTP_CACHE`` (TTLCache) in
        ``BLL_Auth_MFA.py``; entries auto-expire after 120s but persist for the
        full 60s drift window we accept.
        """
        pyotp = pytest.importorskip("pyotp")

        mfa_manager = MultifactorMethodManager(
            requester_id=admin_a.id, model_registry=model_registry
        )
        mfa_method = mfa_manager.create(
            user_id=admin_a.id,
            method_type=MultifactorMethodType.TOTP,
        )
        # Encryption-at-rest: ``totp_secret`` is persisted as a Fernet
        # ciphertext (``fernet:`` prefix). Decrypt before handing to
        # ``pyotp.TOTP``; the verify path does the same internally.
        from zephyrex.lib.SecretEncryption import decrypt_secret

        secret = decrypt_secret(mfa_method.totp_secret)
        code = pyotp.TOTP(secret).now()

        first = mfa_manager.verify_totp_code(secret, code)
        replay = mfa_manager.verify_totp_code(secret, code)
        assert first is True, "First TOTP verification must succeed"
        assert replay is False, (
            "TOTP code accepted on replay within the same window. "
            "BLL_Auth_MFA.py needs a per-(method, time-step) used-codes table."
        )

    @pytest.mark.security
    @pytest.mark.mfa
    def test_totp_replay_persists_across_manager_instances(
        self, admin_a, model_registry
    ):
        """Replay protection must be class-scoped, not instance-scoped.

        Two separate ``MultifactorMethodManager`` objects must not be able to
        accept the same code each. Otherwise an attacker who can race two
        request handlers in the same process would replay successfully.
        """
        pyotp = pytest.importorskip("pyotp")

        manager_a = MultifactorMethodManager(
            requester_id=admin_a.id, model_registry=model_registry
        )
        manager_b = MultifactorMethodManager(
            requester_id=admin_a.id, model_registry=model_registry
        )
        method = manager_a.create(
            user_id=admin_a.id,
            method_type=MultifactorMethodType.TOTP,
        )
        from zephyrex.lib.SecretEncryption import decrypt_secret

        secret = decrypt_secret(method.totp_secret)
        code = pyotp.TOTP(secret).now()

        assert manager_a.verify_totp_code(secret, code) is True
        assert manager_b.verify_totp_code(secret, code) is False, (
            "Replay protection must be shared across manager instances; "
            "the cache must live on the class, not on each instance."
        )

    @pytest.mark.security
    @pytest.mark.mfa
    def test_concurrent_submissions_of_one_code_pass_once(
        self, admin_a, model_registry
    ):
        """#280: the replay guard checked, then marked, in two steps, so
        concurrent submissions of one captured code could all pass."""
        import threading

        pyotp = pytest.importorskip("pyotp")
        from zephyrex.lib.SecretEncryption import decrypt_secret

        manager = MultifactorMethodManager(
            requester_id=admin_a.id, model_registry=model_registry
        )
        method = manager.create(
            user_id=admin_a.id, method_type=MultifactorMethodType.TOTP
        )
        secret = decrypt_secret(method.totp_secret)
        code = pyotp.TOTP(secret).now()
        racers = 16
        start = threading.Barrier(racers)
        results: list = []

        def submit() -> None:
            start.wait()
            results.append(manager.verify_totp_code(secret, code))

        threads = [threading.Thread(target=submit) for _ in range(racers)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert results.count(True) == 1

    @pytest.mark.security
    @pytest.mark.mfa
    def test_totp_rejects_far_future_code(self, admin_a, model_registry):
        """A TOTP code from far outside the valid window must be rejected."""
        import time

        pyotp = pytest.importorskip("pyotp")

        mfa_manager = MultifactorMethodManager(
            requester_id=admin_a.id, model_registry=model_registry
        )
        mfa_method = mfa_manager.create(
            user_id=admin_a.id,
            method_type=MultifactorMethodType.TOTP,
        )
        from zephyrex.lib.SecretEncryption import decrypt_secret

        secret = decrypt_secret(mfa_method.totp_secret)

        # Generate a code 5 minutes in the future.
        future_code = pyotp.TOTP(secret).at(int(time.time()) + 300)
        accepted = mfa_manager.verify_totp_code(secret, future_code)
        assert accepted is False, (
            "TOTP code from 5 minutes in the future was accepted; "
            "valid_window=1 (30s drift) should reject it."
        )
