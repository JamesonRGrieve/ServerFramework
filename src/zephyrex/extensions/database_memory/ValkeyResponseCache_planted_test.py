# SPDX-License-Identifier: AGPL-3.0-or-later
"""A response planted in the Valkey is never served.

Whoever else can write the Valkey (a shared instance, another app on the
host) could plant a response under a key it computes from the method, path,
query and a user id, and the API would serve it to that user as its own
answer. Entries are now signed (see ValkeyResponseCache_signing_test); an
unsigned one is a miss, so the route answers and its fresh response is
cached over the planted one.

This test uses only the response-cache harness, so it also runs against a
tree without signing, where it shows the planted entry being served."""

from __future__ import annotations

import json
from typing import Any, List

from zephyrex.lib import ResponseCache_test as harness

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
