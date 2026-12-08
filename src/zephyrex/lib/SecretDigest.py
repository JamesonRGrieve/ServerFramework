# SPDX-License-Identifier: AGPL-3.0-or-later
"""The stored form of a server-minted secret.

A token, key, state or browser binding the server mints carries enough
random bits (128 or more) that a plain SHA-256 can be neither reversed nor
brute-forced, so it needs no salt or slow hash: storing the digest lets the
row be found by an indexed equality lookup, and a leaked table yields
nothing usable. (A secret a person chooses, a password or a recovery
answer, is not one of these: it is hashed with bcrypt elsewhere.)
"""

import hashlib
import hmac
from typing import Optional


def secret_digest(raw: str) -> str:
    """The SHA-256 hex digest stored in place of ``raw``."""
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def digest_matches(raw: Optional[str], stored: Optional[str]) -> bool:
    """Whether ``raw`` is the secret ``stored`` was made from, compared in
    constant time. A missing secret or digest never matches."""
    if not raw or not stored:
        return False
    return hmac.compare_digest(secret_digest(raw), str(stored))
