# SPDX-License-Identifier: AGPL-3.0-or-later
"""A server-minted secret is stored as its SHA-256 and compared in constant
time; nothing matches a missing secret or digest."""

import hashlib

import pytest

from zephyrex.lib.SecretDigest import digest_matches, secret_digest


def test_the_digest_is_sha256_hex_of_the_utf8_secret() -> None:
    assert secret_digest("abc") == hashlib.sha256(b"abc").hexdigest()
    assert secret_digest("é") == hashlib.sha256("é".encode("utf-8")).hexdigest()


def test_a_secret_matches_its_own_digest_only() -> None:
    stored = secret_digest("token")
    assert digest_matches("token", stored)
    assert not digest_matches("tokem", stored)


@pytest.mark.parametrize(
    "raw, stored", [(None, "x"), ("", "x"), ("token", None), ("token", "")]
)
def test_nothing_matches_a_missing_secret_or_digest(raw, stored) -> None:
    assert not digest_matches(raw, stored)
