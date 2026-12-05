# SPDX-License-Identifier: AGPL-3.0-or-later
"""A chain run reads and writes its records off the event loop, and a
running step learns it was cancelled without polling the database.

A cancel asked for in this process (the cancel ability or route, or an
update setting cancel_requested) wakes the run's watcher at once through
CANCEL_SIGNALS. One asked for in another worker is read by the watcher's
fallback poll, off the loop, every CANCEL_FALLBACK_POLL_SECONDS."""

import asyncio
import threading
from types import SimpleNamespace
from typing import Any, List

import pytest

from zephyrex.extensions.ai_agents.AbilitiesOffLoop_test import _runs_off_the_loop
from zephyrex.extensions.ai_chains import ChainEngine as engine_module
from zephyrex.extensions.ai_chains.BLL_AI_Chains import (
    CANCEL_SIGNALS,
    CancelSignals,
    ChainRunManager,
)
from zephyrex.extensions.ai_chains.ChainEngine import ChainEngine
from zephyrex.logic.AbstractLogicManager import AbstractBLLManager


def engine() -> ChainEngine:
    return ChainEngine(model_registry=None, requester_id="user-1")


def running(run_id: str = "run-1") -> Any:
    return SimpleNamespace(run=SimpleNamespace(id=run_id))


async def until(condition: Any) -> None:
    for _ in range(500):
        if condition():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("never happened")


async def test_a_signal_from_another_thread_sets_the_event():
    signals = CancelSignals()
    event = signals.register("run-1")
    assert signals.watched() == 1
    threading.Thread(target=signals.signal, args=("run-1",)).start()
    await asyncio.wait_for(event.wait(), 2)
    signals.signal("another run")  # nobody watches it: nothing happens
    signals.unregister("run-1", event)
    assert signals.watched() == 0


def test_a_signal_to_a_closed_loop_is_dropped():
    signals = CancelSignals()
    loop = asyncio.new_event_loop()
    event = loop.run_until_complete(_registered(signals))
    loop.close()
    signals.signal("run-1")  # no error
    signals.unregister("run-1", event)


async def _registered(signals: CancelSignals) -> asyncio.Event:
    return signals.register("run-1")


async def test_a_cancel_in_this_process_wakes_the_step_without_polling(
    monkeypatch,
):
    monkeypatch.setattr(engine_module, "CANCEL_FALLBACK_POLL_SECONDS", 60.0)
    runner, reads = engine(), []

    def cancel_requested(state: Any) -> bool:
        reads.append(threading.get_ident())
        return False

    monkeypatch.setattr(runner, "_cancel_requested", cancel_requested)
    watcher = asyncio.ensure_future(runner._watch_for_cancel(running()))
    await until(lambda: CANCEL_SIGNALS.watched() and reads)
    threading.Thread(target=CANCEL_SIGNALS.signal, args=("run-1",)).start()
    await asyncio.wait_for(watcher, 2)
    assert len(reads) == 1, "woken by the signal, not by reading the run again"
    assert threading.get_ident() not in reads
    assert CANCEL_SIGNALS.watched() == 0


async def test_a_cancel_from_another_worker_is_read_off_the_loop(monkeypatch):
    monkeypatch.setattr(engine_module, "CANCEL_FALLBACK_POLL_SECONDS", 0.01)
    runner, reads = engine(), []

    def cancel_requested(state: Any) -> bool:
        reads.append(threading.get_ident())
        return len(reads) >= 3

    monkeypatch.setattr(runner, "_cancel_requested", cancel_requested)
    await asyncio.wait_for(runner._watch_for_cancel(running()), 2)
    assert len(reads) == 3 and threading.get_ident() not in reads
    assert CANCEL_SIGNALS.watched() == 0


async def test_a_cancel_already_asked_for_is_seen_at_once(monkeypatch):
    """Asked for before the watcher started: the first read sees it."""
    monkeypatch.setattr(engine_module, "CANCEL_FALLBACK_POLL_SECONDS", 60.0)
    runner = engine()
    monkeypatch.setattr(runner, "_cancel_requested", lambda state: True)
    await asyncio.wait_for(runner._watch_for_cancel(running()), 2)


class TestAskingToCancelSignals:
    class Runs(ChainRunManager):
        @property
        def requester(self) -> Any:
            return SimpleNamespace(id="user-1")

        @requester.setter
        def requester(self, value: Any) -> None:
            pass

    @pytest.fixture
    def signalled(self, monkeypatch) -> List[str]:
        found: List[str] = []
        monkeypatch.setattr(CANCEL_SIGNALS, "signal", found.append)
        monkeypatch.setattr(
            AbstractBLLManager,
            "update",
            lambda self, id, **kwargs: SimpleNamespace(id=id, **kwargs),
        )
        return found

    def test_an_update_asking_to_stop_signals(self, signalled):
        runs = self.Runs.__new__(self.Runs)
        runs.update("run-1", cancel_requested=True)
        assert signalled == ["run-1"]

    def test_another_update_does_not(self, signalled):
        runs = self.Runs.__new__(self.Runs)
        runs.update("run-1", cancel_requested=False)
        runs.update("run-1")
        assert signalled == []


async def test_a_run_starts_and_finishes_off_the_loop(monkeypatch):
    runner = engine()
    state = running()
    finished_on: List[int] = []

    async def execute(state: Any) -> None:
        return None

    def finish(state: Any, stopped: Any) -> Any:
        finished_on.append(threading.get_ident())
        return {"status": "succeeded"}

    monkeypatch.setattr(runner, "_load_steps", lambda state: None)
    monkeypatch.setattr(runner, "_execute", execute)
    monkeypatch.setattr(runner, "_finish", finish)
    summary = await _runs_off_the_loop(
        monkeypatch, runner, "_start", state, lambda: runner.run("run-1")
    )
    assert summary == {"status": "succeeded"}
    assert finished_on and threading.get_ident() not in finished_on
