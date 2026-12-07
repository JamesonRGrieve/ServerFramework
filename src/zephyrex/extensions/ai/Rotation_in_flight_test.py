# SPDX-License-Identifier: AGPL-3.0-or-later
"""A provider instance is sent no more calls at once than its
``max_in_flight`` setting allows.

A shared decider takes 8 requests at once (2 upstreams of 4 slots), and the
framework sent it every call as it came, so a burst of decisions from many
chats piled up upstream. Every call the rotation sends now passes the
instance's gate (zephyrex.logic.ProviderInFlight): over the limit it waits
in this process, first come first served; a call cancelled while waiting is
never sent; an instance with room is tried before one that is full; and
with ``queue_timeout_seconds`` a wait gives up as a transient failure.
Without the setting nothing changes. The limit is per process.

The rotation's own callable stands in for the provider here, so what is
counted is exactly what the rotation sends."""

from __future__ import annotations

import asyncio
import importlib
from contextlib import contextmanager
from typing import Any, Dict, Iterator, List, Set, Tuple

import pytest
from fastapi import HTTPException

from zephyrex.extensions.ai.PRV_OpenAICompatible import PRV_OpenAICompatible_AI

# Imported by name, so this module also loads on a tree without the limit,
# where its tests fail for what that tree lacks.
try:
    ProviderInFlight: Any = importlib.import_module("zephyrex.logic.ProviderInFlight")
except ImportError:
    ProviderInFlight = None


def gates() -> Dict[str, Any]:
    return ProviderInFlight._gates if ProviderInFlight is not None else {}


class Upstream:
    """Records what reached each instance and how many at once; a call
    whose tag is in ``held`` stays in flight until ``release`` is set."""

    def __init__(self, pause: float = 0.0) -> None:
        self.pause = pause
        self.sent: List[Tuple[str, str]] = []
        self.now: Dict[str, int] = {}
        self.peak: Dict[str, int] = {}
        self.held: Set[str] = set()
        self.release = asyncio.Event()

    async def __call__(self, instance: Any, tag: str) -> str:
        key = str(instance.id)
        self.sent.append((tag, key))
        self.now[key] = self.now.get(key, 0) + 1
        self.peak[key] = max(self.peak.get(key, 0), self.now[key])
        try:
            if tag in self.held:
                await self.release.wait()
            await asyncio.sleep(self.pause)
        finally:
            self.now[key] -= 1
        return f"{tag}@{key}"


def instance_with(provider_instance: Any, **settings: str) -> Any:
    return provider_instance(
        PRV_OpenAICompatible_AI,
        model_name="m",
        settings={"base_url": "http://127.0.0.1:1/v1", **settings},
    )


async def waiting_at(instance: Any, count: int) -> None:
    """Until ``count`` calls wait at ``instance``'s gate."""
    for _ in range(500):
        gate = gates().get(str(instance.id))
        if gate is not None and gate.waiting == count:
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"{count} calls never queued at {instance.id}")


async def in_flight_at(upstream: Upstream, instance: Any, count: int) -> None:
    for _ in range(500):
        if upstream.now.get(str(instance.id), 0) == count:
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"{count} calls never in flight at {instance.id}")


async def test_twenty_calls_with_a_limit_of_eight_never_exceed_eight(
    provider_instance, rotation_over
):
    instance = instance_with(provider_instance, max_in_flight="8")
    rotation = rotation_over(instance)
    upstream = Upstream(pause=0.1)

    answers = await asyncio.gather(
        *(rotation.arotate(upstream, f"call{n}") for n in range(20))
    )

    assert sorted(answers) == sorted(f"call{n}@{instance.id}" for n in range(20))
    assert upstream.peak[str(instance.id)] == 8


async def test_without_a_limit_nothing_waits(provider_instance, rotation_over):
    instance = instance_with(provider_instance)
    rotation = rotation_over(instance)
    upstream = Upstream(pause=0.1)

    await asyncio.gather(*(rotation.arotate(upstream, f"call{n}") for n in range(20)))

    assert upstream.peak[str(instance.id)] == 20
    assert str(instance.id) not in gates()


async def test_a_cancelled_waiter_is_never_sent(provider_instance, rotation_over):
    instance = instance_with(provider_instance, max_in_flight="1")
    rotation = rotation_over(instance)
    upstream = Upstream()
    upstream.held = {"first"}

    first = asyncio.ensure_future(rotation.arotate(upstream, "first"))
    await in_flight_at(upstream, instance, 1)
    gone = asyncio.ensure_future(rotation.arotate(upstream, "gone"))
    await waiting_at(instance, 1)
    gone.cancel()
    with pytest.raises(asyncio.CancelledError):
        await gone
    await waiting_at(instance, 0)

    upstream.release.set()
    assert await first == f"first@{instance.id}"
    assert await rotation.arotate(upstream, "after") == f"after@{instance.id}"
    assert [tag for tag, _ in upstream.sent] == ["first", "after"]


async def test_waiting_calls_are_sent_first_come_first_served(
    provider_instance, rotation_over
):
    instance = instance_with(provider_instance, max_in_flight="1")
    rotation = rotation_over(instance)
    upstream = Upstream()
    upstream.held = {"first"}

    first = asyncio.ensure_future(rotation.arotate(upstream, "first"))
    await in_flight_at(upstream, instance, 1)
    queued = []
    for n, tag in enumerate(("b", "c", "d"), start=1):
        queued.append(asyncio.ensure_future(rotation.arotate(upstream, tag)))
        await waiting_at(instance, n)

    upstream.release.set()
    await asyncio.gather(first, *queued)
    assert [tag for tag, _ in upstream.sent] == ["first", "b", "c", "d"]
    assert upstream.peak[str(instance.id)] == 1


async def test_an_instance_with_room_is_tried_before_queueing(
    provider_instance, rotation_over
):
    full = instance_with(provider_instance, max_in_flight="1")
    spare = instance_with(provider_instance, max_in_flight="1")
    rotation = rotation_over(full, spare)
    upstream = Upstream()
    upstream.held = {"first"}

    first = asyncio.ensure_future(rotation.arotate(upstream, "first"))
    await in_flight_at(upstream, full, 1)
    assert await rotation.arotate(upstream, "second") == f"second@{spare.id}"

    upstream.release.set()
    assert await first == f"first@{full.id}"


async def test_a_queue_timeout_gives_up_as_a_transient_failure(
    provider_instance, rotation_over
):
    instance = instance_with(
        provider_instance, max_in_flight="1", queue_timeout_seconds="0.05"
    )
    rotation = rotation_over(instance)
    upstream = Upstream()
    upstream.held = {"first"}

    first = asyncio.ensure_future(rotation.arotate(upstream, "first"))
    await in_flight_at(upstream, instance, 1)
    with pytest.raises(HTTPException) as exhausted:
        await rotation.arotate(upstream, "late")
    assert exhausted.value.status_code == 500
    assert exhausted.value.detail["attempted_providers"] == [
        {"provider_instance_id": str(instance.id)}
    ]
    assert [tag for tag, _ in upstream.sent] == ["first"]

    upstream.release.set()
    await first
    assert gates()[str(instance.id)].waiting == 0


def test_a_synchronous_rotation_keeps_the_limit(provider_instance, rotation_over):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    instance = instance_with(provider_instance, max_in_flight="3")
    rotation = rotation_over(instance)
    lock = threading.Lock()
    counts = {"now": 0, "peak": 0}

    def call(_instance: Any, tag: str) -> str:
        import time

        with lock:
            counts["now"] += 1
            counts["peak"] = max(counts["peak"], counts["now"])
        time.sleep(0.05)
        with lock:
            counts["now"] -= 1
        return tag

    with ThreadPoolExecutor(max_workers=10) as pool:
        done = list(pool.map(lambda n: rotation.rotate(call, f"call{n}"), range(10)))

    assert sorted(done) == sorted(f"call{n}" for n in range(10))
    assert counts["peak"] == 3


def test_settings_that_are_not_positive_numbers_set_no_limit():
    limits = ProviderInFlight.limits_from
    assert limits({}) == (None, None)
    assert limits({"max_in_flight": "0"}) == (None, None)
    assert limits({"max_in_flight": "eight"}) == (None, None)
    assert limits({"max_in_flight": "8", "queue_timeout_seconds": "2.5"}) == (8, 2.5)
    assert limits({"max_in_flight": "8", "queue_timeout_seconds": "-1"}) == (8, None)


@contextmanager
def settings_reads(registry: Any) -> Iterator[List[str]]:
    """The SELECTs that read provider instance settings while it is open."""
    from sqlalchemy import event
    from sqlalchemy.engine import Engine

    from zephyrex.logic.BLL_Providers import ProviderInstanceSettingModel

    table = ProviderInstanceSettingModel.DB(registry.DB.manager.Base).__tablename__
    seen: List[str] = []

    def record(conn: Any, cursor: Any, statement: str, *rest: Any) -> None:
        lowered = statement.lower().lstrip()
        if lowered.startswith("select") and f"from {table.lower()}" in lowered:
            seen.append(statement)

    event.listen(Engine, "before_cursor_execute", record)
    try:
        yield seen
    finally:
        event.remove(Engine, "before_cursor_execute", record)


async def test_a_call_to_an_instance_without_a_limit_reads_no_settings(
    provider_instance, rotation_over, extension_app
):
    instance = instance_with(provider_instance)
    rotation = rotation_over(instance)
    upstream = Upstream()
    await rotation.arotate(upstream, "warm")

    with settings_reads(extension_app.state.model_registry) as reads:
        for n in range(10):
            await rotation.arotate(upstream, f"call{n}")

    assert reads == []
    assert len(upstream.sent) == 11


async def test_a_limit_set_later_applies_to_the_next_call(
    provider_instance, rotation_over, extension_app
):
    from zephyrex.lib.Environment import env
    from zephyrex.logic.BLL_Providers import ProviderInstanceSettingManager

    instance = instance_with(provider_instance)
    rotation = rotation_over(instance)
    upstream = Upstream(pause=0.1)
    await rotation.arotate(upstream, "warm")

    ProviderInstanceSettingManager(
        model_registry=extension_app.state.model_registry,
        requester_id=env("ROOT_ID"),
    ).create(provider_instance_id=instance.id, key="max_in_flight", value="2")
    await asyncio.gather(*(rotation.arotate(upstream, f"call{n}") for n in range(6)))

    assert upstream.peak[str(instance.id)] == 2
