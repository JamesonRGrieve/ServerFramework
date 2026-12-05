# SPDX-License-Identifier: AGPL-3.0-or-later
"""A memo every worker shares: build an expensive value once, read it anywhere.

A round of requests lands on different uvicorn workers, so a value cached in
one worker's memory is rebuilt by every other (rpg-ai rebuilt each turn's
context once per worker). ``SharedMemo`` keeps the value in Valkey when
``VALKEY_URI`` is set, signed, under a short TTL, and in the process when it
is not (one worker, a test, a CLI)::

    turn_context = SharedMemo("turn-context", ttl=30)

    context = turn_context.get_or_build(round_id, lambda: build_context(round_id))
    ...
    turn_context.invalidate()  # every worker rebuilds on next read

- ``get_or_build`` takes a short lock while it builds, so workers asking for
  the same key at once build it once: the others wait for the value (up to
  ``lock_timeout``) and then build it themselves rather than wait forever.
- ``invalidate()`` bumps the memo's generation: every key of the memo is
  stale at once, in every worker. Workers re-read the generation at most
  once per ``generation_refresh`` seconds (default 1), so another worker's
  invalidation reaches them within that; this worker's own is immediate.
- Valkey failing is not an error: the memo builds the value and carries on.

Every stored value is signed, and the signature is checked before the value
is decoded. Anyone who could write to the Valkey (a shared instance, another
app on the host) used to get code execution in every worker, because values
were unpickled as read. The signature is an HMAC-SHA256, under a key derived
from ``JWT_SECRET``, over the value's storage key and its bytes. A value
that survives a JSON round trip is stored as JSON; anything else is
pickled, and only a value whose signature checks is ever unpickled. A
missing or wrong signature is a miss (logged once per memo), so rotating
``JWT_SECRET`` only empties the memo.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import pickle  # nosec B403 - only signed values are unpickled (_decode)
import threading
import time
from typing import Any, Callable, Dict, Optional, Tuple, TypeVar

from zephyrex.lib.Logging import logger

T = TypeVar("T")

_MISSING = object()

#: The fixed context the memo's signing key is derived under, so the key is
#: never JWT_SECRET itself and never another use's key.
_KEY_CONTEXT = b"zephyrex-shared-memo"
_TAG_BYTES = 32
_JSON = b"j"
_PICKLE = b"p"

_keys: Dict[str, bytes] = {}
_process_key = os.urandom(32)


def _signing_key() -> bytes:
    """HMAC-SHA256(JWT_SECRET, context). Without a JWT_SECRET, a key of this
    process only: other workers' values are then misses, never trusted."""
    from zephyrex.lib.Environment import env

    secret = str(env("JWT_SECRET") or "")
    if not secret:
        return _process_key
    key = _keys.get(secret)
    if key is None:
        key = hmac.new(secret.encode(), _KEY_CONTEXT, hashlib.sha256).digest()
        _keys.clear()
        _keys[secret] = key
    return key


def _tag(storage_key: str, kind: bytes, payload: bytes) -> bytes:
    message = storage_key.encode() + b"\0" + kind + payload
    return hmac.new(_signing_key(), message, hashlib.sha256).digest()


def _encode(storage_key: str, value: Any) -> bytes:
    """The signed bytes stored for ``value`` under ``storage_key``."""
    kind, payload = _PICKLE, b""
    try:
        text = json.dumps(value, separators=(",", ":"), allow_nan=False)
        # Only a value JSON gives back as it was (a tuple comes back a list,
        # an int key a str one: those stay pickled).
        back = json.loads(text)
        if back == value and type(back) is type(value):
            kind, payload = _JSON, text.encode()
    except (TypeError, ValueError):
        pass
    if kind is _PICKLE:
        payload = pickle.dumps(value)
    return _tag(storage_key, kind, payload) + kind + payload


def _decode(storage_key: str, raw: Any) -> Any:
    """The value in ``raw``, or ``_MISSING`` when its signature does not
    check (nothing is decoded then)."""
    if not isinstance(raw, (bytes, bytearray)) or len(raw) <= _TAG_BYTES:
        return _MISSING
    raw = bytes(raw)
    tag, kind, payload = (
        raw[:_TAG_BYTES],
        raw[_TAG_BYTES : _TAG_BYTES + 1],
        raw[_TAG_BYTES + 1 :],
    )
    if kind not in (_JSON, _PICKLE) or not hmac.compare_digest(
        tag, _tag(storage_key, kind, payload)
    ):
        return _MISSING
    if kind == _JSON:
        return json.loads(payload)
    return pickle.loads(payload)  # nosec B301 - signed by this app (checked above)


_client_lock = threading.Lock()
_client: Any = None
_client_uri: Optional[str] = None


def _valkey() -> Any:
    """The shared sync Valkey client for ``VALKEY_URI``, or None."""
    global _client, _client_uri
    from zephyrex.lib.Environment import env

    uri = (env("VALKEY_URI") or "").strip()
    if not uri:
        return None
    with _client_lock:
        if _client is None or _client_uri != uri:
            try:
                import redis

                _client = redis.Redis.from_url(uri)
                _client_uri = uri
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    f"SharedMemo: Valkey unavailable, memo is per-process: {exc}"
                )
                return None
        return _client


class _LocalStore:
    """The per-process stand-in for Valkey (same operations, same TTLs)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._values: Dict[str, Tuple[float, Any]] = {}

    def _live(self, key: str) -> Any:
        entry = self._values.get(key)
        if entry is None:
            return None
        expires, value = entry
        if expires and expires < time.monotonic():
            del self._values[key]
            return None
        return value

    def get(self, key: str) -> Any:
        with self._lock:
            return self._live(key)

    def set(
        self, key: str, value: Any, px: Optional[int] = None, nx: bool = False
    ) -> bool:
        with self._lock:
            if nx and self._live(key) is not None:
                return False
            expires = time.monotonic() + px / 1000 if px else 0.0
            self._values[key] = (expires, value)
            return True

    def incr(self, key: str) -> int:
        with self._lock:
            value = int(self._live(key) or 0) + 1
            self._values[key] = (0.0, value)
            return value

    def delete(self, key: str) -> None:
        with self._lock:
            self._values.pop(key, None)


_local = _LocalStore()


class SharedMemo:
    """See the module doc."""

    def __init__(
        self,
        namespace: str,
        ttl: float = 60.0,
        *,
        lock_timeout: float = 10.0,
        generation_refresh: float = 1.0,
        client: Any = None,
    ) -> None:
        self.namespace = namespace
        self.ttl = ttl
        self.lock_timeout = lock_timeout
        self.generation_refresh = generation_refresh
        self._client = client
        self._generation: Optional[int] = None
        self._generation_read = 0.0
        self._warned_unsigned = False

    # --- storage ---------------------------------------------------------

    def _store(self) -> Any:
        if self._client is not None:
            return self._client
        return _valkey() or _local

    def _call(self, operation: str, *args: Any, **kwargs: Any) -> Any:
        store = self._store()
        try:
            return getattr(store, operation)(*args, **kwargs)
        except Exception as exc:  # noqa: BLE001
            if store is _local:
                raise
            logger.debug(
                f"SharedMemo {self.namespace}: Valkey {operation} failed: {exc}"
            )
            return getattr(_local, operation)(*args, **kwargs)

    def _generation_key(self) -> str:
        return f"zx:memo:{self.namespace}:generation"

    def _current_generation(self) -> int:
        now = time.monotonic()
        if (
            self._generation is None
            or now - self._generation_read >= self.generation_refresh
        ):
            raw = self._call("get", self._generation_key())
            self._generation = int(raw) if raw else 0
            self._generation_read = now
        return self._generation

    def _key(self, key: Any) -> str:
        return f"zx:memo:{self.namespace}:{self._current_generation()}:{key}"

    # --- public API ------------------------------------------------------

    def get(self, key: Any, default: Any = None) -> Any:
        """The value stored under ``key``, or ``default``."""
        storage_key = self._key(key)
        raw = self._call("get", storage_key)
        if raw is None:
            return default
        try:
            value = _decode(storage_key, raw)
        except Exception as exc:  # noqa: BLE001 - signed but unreadable: a miss
            logger.debug(
                f"SharedMemo {self.namespace}: unreadable value for {key}: {exc}"
            )
            return default
        if value is _MISSING:
            if not self._warned_unsigned:
                self._warned_unsigned = True
                logger.warning(
                    "SharedMemo %s: ignored a value without a valid signature "
                    "(written by another writer, or before a JWT_SECRET change)",
                    self.namespace,
                )
            return default
        return value

    def set(self, key: Any, value: Any, ttl: Optional[float] = None) -> None:
        """Store ``value`` under ``key`` for ``ttl`` seconds (the memo's TTL)."""
        seconds = self.ttl if ttl is None else ttl
        storage_key = self._key(key)
        self._call(
            "set",
            storage_key,
            _encode(storage_key, value),
            px=max(1, int(seconds * 1000)),
        )

    def get_or_build(
        self, key: Any, build: Callable[[], T], ttl: Optional[float] = None
    ) -> T:
        """The stored value, or ``build()``'s, stored for the other workers.
        One worker builds a key at a time; the others wait for its value."""
        found = self.get(key, _MISSING)
        if found is not _MISSING:
            return found  # type: ignore[no-any-return]
        lock_key = f"{self._key(key)}:lock"
        lock_ms = max(1, int(self.lock_timeout * 1000))
        if self._call("set", lock_key, b"1", px=lock_ms, nx=True):
            try:
                value = build()
                self.set(key, value, ttl)
                return value
            finally:
                self._call("delete", lock_key)
        deadline = time.monotonic() + self.lock_timeout
        while time.monotonic() < deadline:
            time.sleep(0.05)
            found = self.get(key, _MISSING)
            if found is not _MISSING:
                return found  # type: ignore[no-any-return]
        value = build()
        self.set(key, value, ttl)
        return value

    def invalidate(self) -> None:
        """Make every key of this memo stale, in every worker."""
        self._generation = int(self._call("incr", self._generation_key()))
        self._generation_read = time.monotonic()
