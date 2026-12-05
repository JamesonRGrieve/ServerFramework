# SPDX-License-Identifier: AGPL-3.0-or-later
"""A signed value verifies only under its own key and context, unaltered,
with the JWT_SECRET it was signed under."""

from __future__ import annotations

import pytest

from zephyrex.lib.SignedValues import TAG_BYTES, sign, signing_key, verify

CONTEXT = "zephyrex-signed-values-test"


def test_a_signed_payload_verifies() -> None:
    signed = sign("k", b"payload", CONTEXT)
    assert len(signed) == TAG_BYTES + len(b"payload")
    assert verify("k", signed, CONTEXT) == b"payload"


def test_an_empty_payload_verifies() -> None:
    assert verify("k", sign("k", b"", CONTEXT), CONTEXT) == b""


@pytest.mark.parametrize(
    "stored",
    [
        b"payload",  # written by another writer: no tag
        b"\0" * TAG_BYTES + b"payload",  # a forged tag
        b"short",  # shorter than a tag
        None,
        "a str",
    ],
)
def test_what_this_app_did_not_sign_fails(stored: object) -> None:
    assert verify("k", stored, CONTEXT) is None


def test_a_tampered_payload_fails() -> None:
    signed = sign("k", b"payload", CONTEXT)
    assert verify("k", signed[:-1] + b"X", CONTEXT) is None


def test_a_value_moved_to_another_key_fails() -> None:
    assert verify("other", sign("k", b"payload", CONTEXT), CONTEXT) is None


def test_each_context_has_its_own_key() -> None:
    assert signing_key("a") != signing_key("b")
    assert verify("k", sign("k", b"payload", "a"), "b") is None


def test_a_jwt_secret_rotation_fails_old_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from zephyrex.lib import Environment

    monkeypatch.setattr(Environment.settings, "JWT_SECRET", "first-secret-value")
    signed = sign("k", b"payload", CONTEXT)
    monkeypatch.setattr(Environment.settings, "JWT_SECRET", "second-secret-value")
    assert verify("k", signed, CONTEXT) is None


def test_without_a_jwt_secret_the_key_is_this_process_s_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Never a key anyone could derive (an empty secret): other workers'
    values fail rather than being trusted."""
    import hashlib
    import hmac

    from zephyrex.lib import Environment

    monkeypatch.setattr(Environment.settings, "JWT_SECRET", "")
    empty_secret_key = hmac.new(b"", CONTEXT.encode(), hashlib.sha256).digest()
    assert signing_key(CONTEXT) != empty_secret_key
    assert verify("k", sign("k", b"payload", CONTEXT), CONTEXT) == b"payload"
