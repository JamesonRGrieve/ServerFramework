# SPDX-License-Identifier: AGPL-3.0-or-later
"""Sign what this app stores where others could write, and check it on read.

A value read back from a shared store (Valkey) is trusted only if this app
wrote it: whoever else can write there (a shared instance, another app on
the host) must not be able to plant a cached session, a cached user or a
pickled object. :func:`sign` prefixes the payload with an HMAC-SHA256 tag
over the storage key and the payload. :func:`verify` returns the payload
only when the tag checks (``hmac.compare_digest``), else None::

    from zephyrex.lib.SignedValues import sign, verify

    stored = sign(key, payload, context="zephyrex-entity-cache")
    payload = verify(key, stored, context="zephyrex-entity-cache")  # or None

- The tag covers ``key``, so a signed value moved under another key fails.
- Each ``context`` gets its own key, derived from ``JWT_SECRET``
  (HMAC-SHA256(JWT_SECRET, context)): uses never share a key, and the key is
  never JWT_SECRET itself. Rotating JWT_SECRET makes every stored value fail
  to verify, which a cache treats as a miss.
- Without a JWT_SECRET, the key is random per process, so values another
  worker wrote fail rather than being trusted.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import threading
from typing import Dict, Optional, Tuple, Union

#: Bytes of the tag :func:`sign` puts before the payload.
TAG_BYTES = 32

_lock = threading.Lock()
_keys: Dict[Tuple[str, bytes], bytes] = {}
_process_secret = os.urandom(32)

Bytesish = Union[bytes, bytearray, memoryview]


def _context_bytes(context: Union[str, bytes]) -> bytes:
    return context.encode() if isinstance(context, str) else bytes(context)


def signing_key(context: Union[str, bytes]) -> bytes:
    """The key ``context`` signs with: HMAC-SHA256(JWT_SECRET, context), or
    a process-random key when JWT_SECRET is unset."""
    from zephyrex.lib.Environment import env

    secret = str(env("JWT_SECRET") or "")
    label = _context_bytes(context)
    root = secret.encode() if secret else _process_secret
    cache_key = (secret, label)
    with _lock:
        key = _keys.get(cache_key)
        if key is None:
            if len(_keys) > 64:  # a rotated secret's keys are never asked again
                _keys.clear()
            key = _keys[cache_key] = hmac.new(root, label, hashlib.sha256).digest()
    return key


def _tag(key: str, payload: bytes, context: Union[str, bytes]) -> bytes:
    message = key.encode() + b"\0" + payload
    return hmac.new(signing_key(context), message, hashlib.sha256).digest()


def sign(key: str, payload: Bytesish, context: Union[str, bytes]) -> bytes:
    """``payload`` with its tag before it, for storing under ``key``."""
    data = bytes(payload)
    return _tag(key, data, context) + data


def verify(key: str, signed: object, context: Union[str, bytes]) -> Optional[bytes]:
    """The payload of ``signed`` (read from under ``key``), or None when it
    is not bytes, is too short, or its tag does not check."""
    if not isinstance(signed, (bytes, bytearray, memoryview)):
        return None
    raw = bytes(signed)
    if len(raw) < TAG_BYTES:
        return None
    tag, payload = raw[:TAG_BYTES], raw[TAG_BYTES:]
    if not hmac.compare_digest(tag, _tag(key, payload, context)):
        return None
    return payload
