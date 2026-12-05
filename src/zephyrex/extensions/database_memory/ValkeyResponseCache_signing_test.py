# SPDX-License-Identifier: AGPL-3.0-or-later
"""The response cache serves only what this app cached.

Whoever else can write the Valkey (a shared instance, another app on the
host) could plant a response under a key it computes from the method, path,
query and a user id, and the API would serve it to that user as its own
answer. Every entry is now signed under its key (zephyrex.lib.SignedValues,
context ``zephyrex-response-cache``); one that does not verify (unsigned,
altered, or moved from another key) is a miss, so the route answers and its
fresh response is cached over the planted one."""

from __future__ import annotations

import json
from typing import Any, List

import pytest

from zephyrex.extensions.database_memory.ValkeyResponseCache import (
    SIGNING_CONTEXT,
    ValkeyResponseCache,
)
from zephyrex.lib import ResponseCache_test as harness
from zephyrex.lib.SignedValues import sign

FORGED = {
    "status_code": 200,
    "body": json.dumps({"served": "forged"}),
    "headers": {},
    "etag": '"forged"',
}

valkey = harness.valkey


def cached_keys(store: Any) -> List[str]:
    return [k for k in store.store if k.startswith("resp:") and ":gen:" not in k]


def test_a_planted_unsigned_response_is_never_served(valkey):
    client = harness._client(valkey)
    assert harness._read(client).json() == {"served": 1}
    (key,) = cached_keys(valkey)
    valkey.store[key] = json.dumps(FORGED).encode()

    assert harness._read(client).json() == {"served": 2}
    # The route's own answer was cached over the planted entry.
    assert harness._read(client).json() == {"served": 2}


async def test_an_altered_entry_is_a_miss():
    store = harness.FakeValkey()
    cache = ValkeyResponseCache(store)
    await cache.put("resp:v1/widget:0:abc", 200, '{"ok": true}', {})
    signed = store.store["resp:v1/widget:0:abc"]
    store.store["resp:v1/widget:0:abc"] = signed.replace(b"true", b"null")
    assert await cache.get("resp:v1/widget:0:abc") is None


async def test_an_entry_moved_from_another_key_is_a_miss():
    store = harness.FakeValkey()
    cache = ValkeyResponseCache(store)
    await cache.put("resp:v1/widget:0:alice", 200, '{"mine": "alice"}', {})
    store.store["resp:v1/widget:0:bob"] = store.store["resp:v1/widget:0:alice"]
    assert await cache.get("resp:v1/widget:0:bob") is None
    kept = await cache.get("resp:v1/widget:0:alice")
    assert kept is not None and kept["body"] == '{"mine": "alice"}'


async def test_an_entry_signed_for_another_context_is_a_miss():
    store = harness.FakeValkey()
    cache = ValkeyResponseCache(store)
    key = "resp:v1/widget:0:abc"
    store.store[key] = sign(key, json.dumps(FORGED).encode(), "zephyrex-entity-cache")
    assert await cache.get(key) is None
    store.store[key] = sign(key, json.dumps(FORGED).encode(), SIGNING_CONTEXT)
    ours = await cache.get(key)
    assert ours is not None and ours["etag"] == '"forged"'


@pytest.mark.parametrize("raw", [b"", b"x", b"\x00" * 32 + b"{}", "not bytes"])
async def test_short_or_foreign_values_are_misses(raw):
    store = harness.FakeValkey()
    cache = ValkeyResponseCache(store)
    store.store["resp:v1/widget:0:abc"] = raw
    assert await cache.get("resp:v1/widget:0:abc") is None


async def test_without_a_jwt_secret_only_this_process_s_entries_are_served(
    monkeypatch,
):
    """With no JWT_SECRET the key is random per process: an entry signed
    with a key anyone could derive (an empty secret), or by another worker,
    is a miss. Nothing unverified is ever served."""
    import hashlib
    import hmac

    from zephyrex.lib import Environment, SignedValues

    monkeypatch.setattr(Environment.settings, "JWT_SECRET", "")
    monkeypatch.setattr(SignedValues, "_keys", {})
    store = harness.FakeValkey()
    cache = ValkeyResponseCache(store)
    key = "resp:v1/widget:0:abc"

    payload = json.dumps(FORGED).encode()
    derivable = hmac.new(b"", SIGNING_CONTEXT.encode(), hashlib.sha256).digest()
    tag = hmac.new(derivable, key.encode() + b"\0" + payload, hashlib.sha256)
    store.store[key] = tag.digest() + payload
    assert await cache.get(key) is None

    await cache.put(key, 200, '{"ok": true}', {})
    assert await cache.get(key) is not None
    monkeypatch.setattr(SignedValues, "_process_secret", b"another worker")
    monkeypatch.setattr(SignedValues, "_keys", {})
    assert await cache.get(key) is None
