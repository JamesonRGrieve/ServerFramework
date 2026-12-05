# SPDX-License-Identifier: AGPL-3.0-or-later
"""A rotation attempt and an ability's dispatcher run a synchronous callable
off the event loop: a provider method (or a backend selector) that blocks
on its database or network must not hold every other request on the loop.
A sync callable sleeping 1 s runs while a concurrent coroutine keeps
ticking; results, raised errors and context variables come through."""

from __future__ import annotations

import asyncio
import contextvars
import time
from typing import Any, List

import pytest

from zephyrex.extensions.AbstractExtensionProvider import _dispatcher
from zephyrex.logic.BLL_Providers import _adrive_rotation, _CallProvider

WHO: contextvars.ContextVar[str] = contextvars.ContextVar("who", default="nobody")


async def ticks_during(work: Any) -> tuple:
    """``work``'s result and how often a 50 ms ticker ran meanwhile."""
    ticks: List[float] = []
    done = asyncio.Event()

    async def ticker() -> None:
        while not done.is_set():
            ticks.append(time.monotonic())
            await asyncio.sleep(0.05)

    running = asyncio.create_task(ticker())
    try:
        result = await work
    finally:
        done.set()
        await running
    return result, len(ticks)


def one_attempt(instance: str = "instance-1") -> Any:
    result = yield _CallProvider(instance, ("a",), {"k": "v"})
    return result


def slow(instance: str, *args: Any, **kwargs: Any) -> Any:
    time.sleep(1)
    return (instance, args, kwargs, WHO.get())


async def test_a_sync_rotation_attempt_does_not_stall_the_loop():
    WHO.set("alice")
    result, ticks = await ticks_during(_adrive_rotation(one_attempt(), slow))
    assert result == ("instance-1", ("a",), {"k": "v"}, "alice")
    assert ticks >= 10  # On the loop, the ticker could not have run at all.


async def test_an_async_attempt_is_awaited_on_the_loop():
    async def answer(instance: str, *args: Any, **kwargs: Any) -> str:
        return f"{instance}:{WHO.get()}"

    WHO.set("bob")
    assert await _adrive_rotation(one_attempt(), answer) == "instance-1:bob"


async def test_a_sync_attempts_error_reaches_the_rotation_policy():
    def failing(instance: str, *args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("down")

    def policy() -> Any:
        try:
            yield _CallProvider("instance-1", (), {})
        except RuntimeError as exc:
            return f"advanced past {exc}"
        return "not reached"

    assert await _adrive_rotation(policy(), failing) == "advanced past down"


async def test_a_sync_backend_behind_an_async_ability_does_not_stall_the_loop():
    async def own(x: int) -> str:
        return "native"

    def backend(x: int) -> str:
        time.sleep(1)
        return f"backend {x} as {WHO.get()}"

    def select(ability: str, arguments: dict) -> str:
        time.sleep(0.2)  # A selector reading its database.
        return "remote"

    dispatch = _dispatcher("ask", own, {"remote": backend}, select)
    WHO.set("carol")
    result, ticks = await ticks_during(dispatch(3))
    assert result == "backend 3 as carol"
    assert ticks >= 12


async def test_an_async_selector_and_the_native_ability_still_work():
    async def own(x: int) -> str:
        return f"native {x}"

    async def select(ability: str, arguments: dict) -> Any:
        return None

    assert await _dispatcher("ask", own, {}, select)(5) == "native 5"


@pytest.mark.parametrize("chosen", ["remote", None])
def test_a_sync_ability_stays_sync(chosen):
    def own(x: int) -> str:
        return "native"

    dispatch = _dispatcher(
        "ask", own, {"remote": lambda x: "backend"}, lambda *_: chosen
    )
    assert dispatch(1) == ("backend" if chosen else "native")


SPAN: contextvars.ContextVar[str] = contextvars.ContextVar("span", default="none")


def blocking_steps() -> Any:
    """A rotation whose own work blocks (its database reads), with a span
    (a context variable set before a yield and reset after it)."""
    time.sleep(0.5)  # Reading the rotation's instances.
    token = SPAN.set("rotate")
    try:
        result = yield _CallProvider("instance-1", (), {})
        time.sleep(0.5)  # Recording the attempt.
    finally:
        SPAN.reset(token)  # A reset in another context would raise.
    return result


async def test_the_rotations_own_blocking_work_does_not_stall_the_loop():
    async def answer(instance: str) -> str:
        return f"{instance} in {SPAN.get()}"

    result, ticks = await ticks_during(_adrive_rotation(blocking_steps(), answer))
    assert result == "instance-1 in rotate"  # The attempt sees the step's span.
    assert ticks >= 15
    assert SPAN.get() == "none"  # The caller's context is its own.


def test_a_sync_attempt_sees_the_steps_context_too():
    def answer(instance: str) -> str:
        return SPAN.get()

    assert asyncio.run(_adrive_rotation(blocking_steps(), answer)) == "rotate"
