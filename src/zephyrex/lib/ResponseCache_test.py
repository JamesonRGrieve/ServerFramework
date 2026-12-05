# SPDX-License-Identifier: AGPL-3.0-or-later
"""A write retires its resource's cached responses, and a failed
retirement fails the resource's cache closed.

The write path used to swallow any invalidation failure without a log
(app.py, and ValkeyResponseCache.invalidate_prefix at debug level), so the
pre-write response kept being served; and it retired only the written
path's own keys, so a write to /v1/team/123 left the cached /v1/team list
stale."""

from typing import Any, Dict, List, Optional

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from zephyrex.extensions.database_memory.ValkeyResponseCache import (
    ValkeyResponseCache,
)
from zephyrex.lib import ResponseCache as rc
from zephyrex.lib.ResponseCache import (
    ResponseCacheInvalidationMiddleware,
    cache_bypassed,
    cache_resource,
    cached_response,
    invalidate_after_write,
)


class FakeValkey:
    """The commands ValkeyResponseCache uses, in memory; ``incr`` fails the
    next ``failing_incr`` times."""

    def __init__(self) -> None:
        self.store: Dict[str, Any] = {}
        self.failing_incr = 0
        self.unreadable = False
        self.events: List[str] = []

    async def get(self, key: str) -> Any:
        if self.unreadable:
            raise ConnectionError("valkey unreachable")
        return self.store.get(key)

    async def set(self, key: str, value: Any, ex: Optional[int] = None) -> None:
        self.store[key] = value

    async def incr(self, key: str) -> int:
        self.events.append("incr")
        if self.failing_incr:
            self.failing_incr -= 1
            raise ConnectionError("valkey unreachable")
        self.store[key] = int(self.store.get(key) or 0) + 1
        return int(self.store[key])


@pytest.fixture
def valkey(monkeypatch) -> FakeValkey:
    client = FakeValkey()
    monkeypatch.setattr(rc, "_response_cache", ValkeyResponseCache(client))
    monkeypatch.setattr(rc, "_bypass_until", {})
    return client


def _client(valkey: FakeValkey, root_path: str = "") -> TestClient:
    app = FastAPI()
    served = {"widgets": 0}

    @app.get("/v1/widget")
    @cached_response(ttl=60, vary_on_user=False)
    async def list_widgets(request: Request) -> JSONResponse:
        served["widgets"] += 1
        return JSONResponse({"served": served["widgets"]})

    @app.post("/v1/widget/{widget_id}")
    async def write_widget(widget_id: str) -> Dict[str, str]:
        valkey.events.append("route")
        return {"id": widget_id}

    @app.post("/v1/widget/{widget_id}/refused", status_code=409)
    async def refused(widget_id: str) -> Dict[str, str]:
        return {"id": widget_id}

    app.add_middleware(ResponseCacheInvalidationMiddleware)
    return TestClient(app, root_path=root_path)


def _read(client: TestClient, prefix: str = "") -> Any:
    response = client.get(f"{prefix}/v1/widget")
    assert response.status_code == 200, response.text
    return response


# --- the resource ---------------------------------------------------------


@pytest.mark.parametrize(
    "path, resource",
    [
        ("/v1/team", "v1/team"),
        ("/v1/team/", "v1/team"),
        ("/v1/team/123", "v1/team"),
        ("/v1/team/123/user", "v1/team"),
        ("//v1//team", "v1/team"),
        ("/graphql", "graphql"),
        ("/", ""),
    ],
)
def test_cache_resource(path, resource):
    assert cache_resource(path) == resource


# --- a write retires its resource ---------------------------------------


def test_a_read_is_cached(valkey):
    client = _client(valkey)
    assert _read(client).headers["x-cache"] == "MISS"
    hit = _read(client)
    assert hit.headers["x-cache"] == "HIT"
    assert hit.json() == {"served": 1}


def test_a_write_to_a_record_retires_the_cached_list(valkey):
    client = _client(valkey)
    _read(client)
    assert client.post("/v1/widget/7").status_code == 200
    after = _read(client)
    assert after.headers["x-cache"] == "MISS"
    assert after.json() == {"served": 2}


def test_the_resource_is_retired_before_the_answer_starts(valkey):
    client = _client(valkey)
    client.post("/v1/widget/7")
    assert valkey.events == ["route", "incr"]
    # The incr ran inside send(http.response.start): the client had no
    # answer yet when the cache was retired.


def test_a_refused_write_retires_nothing(valkey):
    client = _client(valkey)
    _read(client)
    assert client.post("/v1/widget/7/refused").status_code == 409
    assert "incr" not in valkey.events
    assert _read(client).headers["x-cache"] == "HIT"


def test_a_read_retires_nothing(valkey):
    client = _client(valkey)
    _read(client)
    _read(client)
    assert "incr" not in valkey.events


def test_under_a_root_path_a_write_retires_what_reads_cached(valkey):
    client = _client(valkey, root_path="/api")
    _read(client, "/api")
    assert _read(client, "/api").headers["x-cache"] == "HIT"
    client.post("/api/v1/widget/7")
    assert _read(client, "/api").headers["x-cache"] == "MISS"


# --- a failed retirement fails the cache closed ---------------------------


def test_one_failure_is_retried(valkey, caplog):
    client = _client(valkey)
    _read(client)
    valkey.failing_incr = 1
    with caplog.at_level("WARNING"):
        client.post("/v1/widget/7")
    assert valkey.events.count("incr") == 2
    assert not cache_bypassed("v1/widget")
    assert "invalidation" not in caplog.text
    assert _read(client).headers["x-cache"] == "MISS"


def test_a_failed_invalidation_bypasses_the_cache_and_logs(valkey, caplog):
    client = _client(valkey)
    _read(client)
    assert _read(client).headers["x-cache"] == "HIT"
    valkey.failing_incr = 2
    with caplog.at_level("WARNING", logger="zephyrex.lib.ResponseCache"):
        assert client.post("/v1/widget/7").status_code == 200
    assert "v1/widget" in caplog.text and "failed 2 times" in caplog.text
    # The pre-write response is still in the store, but no read sees it.
    for expected in (2, 3):
        read = _read(client)
        assert "x-cache" not in read.headers
        assert read.json() == {"served": expected}


def test_the_bypass_ends_once_the_stale_responses_have_expired(valkey, monkeypatch):
    clock = {"now": 1000.0}
    monkeypatch.setattr(rc.time, "monotonic", lambda: clock["now"])
    client = _client(valkey)
    valkey.failing_incr = 2
    client.post("/v1/widget/7")
    assert cache_bypassed("v1/widget")
    clock["now"] += rc._longest_ttl - 1
    assert cache_bypassed("v1/widget")
    clock["now"] += 2
    assert not cache_bypassed("v1/widget")
    assert _read(client).headers["x-cache"] == "MISS"


def test_the_bypass_covers_the_longest_cached_ttl(valkey, monkeypatch):
    monkeypatch.setattr(rc, "_longest_ttl", rc._longest_ttl)
    cached_response(ttl=900)
    assert rc._longest_ttl == 900


def test_other_resources_keep_their_cache(valkey):
    valkey.failing_incr = 2
    _client(valkey).post("/v1/widget/7")
    assert cache_bypassed("v1/widget")
    assert not cache_bypassed("v1/team")


def test_an_unreadable_generation_serves_from_the_source(valkey, caplog):
    client = _client(valkey)
    _read(client)
    valkey.unreadable = True
    with caplog.at_level("WARNING", logger="zephyrex.lib.ResponseCache"):
        read = _read(client)
    assert "x-cache" not in read.headers
    assert read.json() == {"served": 2}
    assert "unreadable" in caplog.text


# --- no cache wired ------------------------------------------------------


def test_without_a_cache_nothing_is_invalidated(monkeypatch):
    monkeypatch.setattr(rc, "_response_cache", None)
    import asyncio

    assert asyncio.run(invalidate_after_write("/v1/widget/7")) is True
