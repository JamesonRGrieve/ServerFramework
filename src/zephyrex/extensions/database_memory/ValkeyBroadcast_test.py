# SPDX-License-Identifier: AGPL-3.0-or-later
"""Against a real Valkey server (``ZEPHYREX_TEST_VALKEY_SERVER`` names its
binary; skipped where none is configured): broadcast events reach every
process, work events reach one, room changes cross buses, and the admin
CLI's cache clearing removes exactly the touched tables' keys.

Each "process" is its own transport and bus, as two server processes would
have."""

from __future__ import annotations

import asyncio
import os
import socket
import subprocess
import time
from collections.abc import Iterator
from typing import Any

import pytest
from pydantic import BaseModel

from zephyrex.extensions.database_memory.PRV_Valkey import (
    PRV_Valkey,
    ValkeyConnectionStub,
)

VALKEY_SERVER = os.environ.get("ZEPHYREX_TEST_VALKEY_SERVER", "")
DELIVERY_TIMEOUT_SECONDS = 5.0
START_TIMEOUT_SECONDS = 30.0
START_ATTEMPTS = 3

pytestmark = pytest.mark.skipif(
    not VALKEY_SERVER, reason="ZEPHYREX_TEST_VALKEY_SERVER names no valkey-server"
)


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _start_valkey() -> tuple[subprocess.Popen, int]:
    """A valkey-server on a free port, once it accepts connections. A server
    that exits lost its port to another process between the probe and its
    bind (xdist workers start them at once): it is tried again on a new port.
    The start allowance is generous for a loaded runner (58133, zxs-full-9)."""
    reasons: list[str] = []
    for _ in range(START_ATTEMPTS):
        port = _free_port()
        server = subprocess.Popen(
            [VALKEY_SERVER, "--port", str(port), "--bind", "127.0.0.1"]
            + ["--save", "", "--appendonly", "no"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        deadline = time.monotonic() + START_TIMEOUT_SECONDS
        while server.poll() is None and time.monotonic() < deadline:
            try:
                socket.create_connection(("127.0.0.1", port), timeout=0.5).close()
            except OSError:
                time.sleep(0.1)
                continue
            if server.stderr is not None:
                server.stderr.close()
            return server, port
        server.kill()
        _, err = server.communicate(timeout=10)
        exited = "exited" if server.returncode not in (None, -9) else "timed out"
        reasons.append(f"{port} {exited}: {err.decode(errors='replace')[-300:]}")
    raise RuntimeError(f"valkey-server did not start: {reasons}")


@pytest.fixture
def valkey_url() -> Iterator[str]:
    """A fresh, empty Valkey for one test."""
    server, port = _start_valkey()
    url = f"redis://127.0.0.1:{port}/0"
    try:
        yield url
    finally:
        PRV_Valkey._connections.pop(url, None)
        server.terminate()
        server.wait(timeout=10)


def _transport(url: str) -> Any:
    return PRV_Valkey.build_streams_transport(
        ValkeyConnectionStub(api_key=url), consumer_group="zephyrex"
    )


async def _until(condition: Any) -> None:
    deadline = time.monotonic() + DELIVERY_TIMEOUT_SECONDS
    while not condition():
        if time.monotonic() > deadline:
            return
        await asyncio.sleep(0.05)


async def test_a_broadcast_reaches_every_process(valkey_url: str) -> None:
    first, second = _transport(valkey_url), _transport(valkey_url)
    heard: dict[str, list[bytes]] = {"first": [], "second": []}

    def hearer(name: str) -> Any:
        async def hear(payload: bytes) -> None:
            heard[name].append(payload)

        return hear

    await first.subscribe_broadcast("rooms.test", hearer("first"))
    await second.subscribe_broadcast("rooms.test", hearer("second"))
    await first.broadcast("rooms.test", b"change-1")
    await _until(lambda: heard["first"] and heard["second"])
    await first.close()
    await second.close()
    assert heard == {"first": [b"change-1"], "second": [b"change-1"]}


async def test_work_still_goes_to_one_consumer(valkey_url: str) -> None:
    first, second = _transport(valkey_url), _transport(valkey_url)
    taken: list[bytes] = []

    async def take(payload: bytes) -> None:
        taken.append(payload)

    await first.subscribe("jobs.test", take)
    await second.subscribe("jobs.test", take)
    await first.send("jobs.test", b"job-1")
    await _until(lambda: taken)
    await asyncio.sleep(1.5)  # long enough for a second delivery to show
    await first.close()
    await second.close()
    assert taken == [b"job-1"]


async def test_a_room_change_reaches_every_processs_bus(valkey_url: str) -> None:
    from zephyrex.extensions.rooms.BLL_Rooms import RoomChange, RoomRef
    from zephyrex.logic.EventBus import RedisStreamsEventBus

    buses = [RedisStreamsEventBus(transport=_transport(valkey_url)) for _ in range(2)]
    heard: list[list[RoomChange]] = [[], []]
    for bus, inbox in zip(buses, heard):

        def hear(event: BaseModel, inbox: list[RoomChange] = inbox) -> None:
            assert isinstance(event, RoomChange)
            inbox.append(event)

        bus.subscribe(RoomChange, hear)
    await asyncio.sleep(0.5)  # subscriptions are wired on the running loop

    change = RoomChange(
        id="c1",
        room=RoomRef(type="scene", id="s1"),
        record=RoomRef(type="scene_token", id="t1"),
        op="updated",
        etag='"v2"',
        changed_at="2026-11-21T00:00:00",
    )
    await buses[0].publish(change)
    await _until(lambda: heard[0] and heard[1])
    for bus in buses:
        await bus.close()
    assert heard == [[change], [change]]


def test_cli_clears_only_the_touched_tables_keys(valkey_url: str, monkeypatch) -> None:
    import redis

    from zephyrex.cli.Context import clear_shared_caches
    from zephyrex.lib.Environment import settings

    client = redis.Redis.from_url(valkey_url)
    for key in (
        "entity:teams:1",
        "idx:teams:name:a",
        "resp:v1/team:abc",
        "entity:users:1",
        "resp:v1/user:abc",
    ):
        client.set(key, "x")
    monkeypatch.setattr(settings, "VALKEY_URI", valkey_url, raising=False)

    assert clear_shared_caches({"teams": "team"}) == ["teams"]
    keys = client.keys("*")
    # The team's entity and index keys go; its response keys are retired by
    # bumping the resource's generation (eec3c948), not by deleting them.
    assert sorted(k.decode() if isinstance(k, bytes) else k for k in keys) == [
        "entity:users:1",
        "resp:gen:v1/team",
        "resp:v1/team:abc",
        "resp:v1/user:abc",
    ]
    generation = client.get("resp:gen:v1/team")
    assert generation is not None
    assert int(generation) == 1
    client.close()


def test_a_publish_off_the_home_loop_leaves_no_connection_open(
    valkey_url: str,
) -> None:
    """rpg-ai dev at cb76a343, 2026-12-15: a send from a passing loop used a
    one-off client whose pool was never closed, so its socket stayed open
    until collected after the loop closed ("Event loop is closed" in
    StreamWriter.__del__). With collection off, any socket left open shows
    on the server."""
    import gc
    import threading

    from redis import asyncio as redis_asyncio

    import zephyrex.extensions.database_memory.ValkeyHomeLoop as home_module

    async def clients() -> int:
        probe = redis_asyncio.from_url(valkey_url)
        try:
            return len(await probe.client_list()) - 1
        finally:
            await probe.aclose(close_connection_pool=True)

    home = asyncio.new_event_loop()
    thread = threading.Thread(target=home.run_forever, daemon=True)
    thread.start()
    home_module.set_home_loop(home)
    transport = _transport(valkey_url)
    was_enabled = gc.isenabled()
    gc.disable()
    try:
        before = asyncio.run(clients())
        for _ in range(3):
            asyncio.run(transport.send("topic", b"{}"))
            asyncio.run(transport.broadcast("topic", b"{}"))
        after = asyncio.run(clients())
    finally:
        if was_enabled:
            gc.enable()
        home_module.set_home_loop(None)
        asyncio.run_coroutine_threadsafe(transport.close(), home).result(10)
        home.call_soon_threadsafe(home.stop)
        thread.join(timeout=5)
        home.close()
    assert after == before
