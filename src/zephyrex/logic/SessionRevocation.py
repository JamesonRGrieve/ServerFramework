# SPDX-License-Identifier: AGPL-3.0-or-later
"""A revoked session stays revoked even when its cache entry outlives it.

``UserManager._enforce_session_not_revoked`` trusts a cached "valid" entry
for a session (the entity cache's ``session`` table) and skips the database.
Revocation deletes that entry; when the delete failed (a Valkey timeout or
failover blip while reads still worked) the revoked session was honoured
until the entry's TTL ran out. Every revocation now also leaves a mark:

- :func:`mark_session_revoked` records the session in this process (held
  ``TOMBSTONE_SECONDS``), and writes a signed tombstone through the entity
  cache (table ``TOMBSTONE_TABLE``), keyed by the session key's SHA-256 so
  raw session keys never appear in Valkey key names.
- :func:`session_revoked` is True when either says so. A cached "valid"
  entry is then ignored and the database decides.

A tombstone whose signature does not verify counts for nothing: a forged one
can at most cost a database read, never accept or refuse a session.
"""

from __future__ import annotations

import hashlib
import threading
import time
from typing import Dict

from zephyrex.lib.Logging import logger
from zephyrex.lib.SignedValues import TAG_BYTES, sign, verify

REVOCATION_CONTEXT = "zephyrex-session-revocation"
TOMBSTONE_TABLE = "session-revoked"
#: The positive session cache's TTL (15 s) plus a margin.
TOMBSTONE_SECONDS = 45.0

_REVOKED = b"revoked"

_lock = threading.Lock()
_revoked_here: Dict[str, float] = {}


def _digest(session_key: str) -> str:
    return hashlib.sha256(session_key.encode()).hexdigest()


def _signed_name(digest: str) -> str:
    return f"{TOMBSTONE_TABLE}:{digest}"


def _tag(digest: str) -> str:
    return sign(_signed_name(digest), _REVOKED, REVOCATION_CONTEXT)[:TAG_BYTES].hex()


def _revoked_in_this_process(session_key: str) -> bool:
    now = time.monotonic()
    with _lock:
        until = _revoked_here.get(session_key)
        if until is None:
            return False
        if until < now:
            del _revoked_here[session_key]
            return False
        return True


def mark_session_revoked(session_key: str) -> None:
    """Record that ``session_key`` was revoked: in this process, and as a
    signed tombstone other workers read. Never raises."""
    if not session_key:
        return
    now = time.monotonic()
    with _lock:
        for key in [k for k, until in _revoked_here.items() if until < now]:
            del _revoked_here[key]
        _revoked_here[session_key] = now + TOMBSTONE_SECONDS
    try:
        from zephyrex.logic.AbstractLogicManager import (
            _cache_sync_run,
            get_entity_cache,
        )

        cache = get_entity_cache()
        if cache is None:
            return
        digest = _digest(session_key)
        _cache_sync_run(cache.put(TOMBSTONE_TABLE, digest, {"tag": _tag(digest)}))
    except Exception as exc:  # noqa: BLE001 - this process still knows
        logger.warning("Session revocation tombstone not written: %s", exc)


def session_revoked(session_key: str) -> bool:
    """Whether ``session_key`` was revoked within the tombstone window, by
    this process or (signed tombstone) any other."""
    if not session_key:
        return False
    if _revoked_in_this_process(session_key):
        return True
    try:
        from zephyrex.logic.AbstractLogicManager import (
            _cache_sync_run,
            get_entity_cache,
        )

        cache = get_entity_cache()
        if cache is None:
            return False
        digest = _digest(session_key)
        found = _cache_sync_run(cache.get_by_id(TOMBSTONE_TABLE, digest))
    except Exception as exc:  # noqa: BLE001 - unknown: the caller reads the DB
        logger.debug("Session revocation tombstone unreadable: %s", exc)
        return True
    if not isinstance(found, dict):
        return False
    tag = found.get("tag")
    if not isinstance(tag, str):
        return False
    try:
        signed = bytes.fromhex(tag) + _REVOKED
    except ValueError:
        return False
    return verify(_signed_name(digest), signed, REVOCATION_CONTEXT) is not None
