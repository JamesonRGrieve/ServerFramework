# SPDX-License-Identifier: AGPL-3.0-or-later
"""Synchronous manager work runs off the event loop: a slow synchronous
route does not hold a concurrent request, on a custom route, a legacy
custom route or a generated CRUD route; and the loop watchdog names the code
that holds the loop when something still does."""

import asyncio
import contextvars
import inspect
import threading
import time
from typing import Any, Dict, List

import anyio
import httpx
import pytest
from fastapi import APIRouter, FastAPI
from pydantic import BaseModel

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.AbstractExtensionProvider import ability
from zephyrex.extensions.auth_api_keys.EXT_Auth_APIKeys import EXT_Auth_APIKeys
from zephyrex.lib import LoopWatchdog as watchdog_module
from zephyrex.lib import OffLoop as off_loop_module
from zephyrex.lib.CustomRoute import custom_route, register_custom_routes
from zephyrex.lib.LoopWatchdog import LoopWatchdog
from zephyrex.lib.OffLoop import (
    call_off_loop,
    keep_off_loop,
    off_loop,
    runs_on_loop,
)
from zephyrex.logic.AbstractLogicManager import AbstractBLLManager
from zephyrex.pydantic2.fastapi.router import generate_routers_from_model_registry

SLOW_SECONDS = 1.0


class Reply(BaseModel):
    thread: str
    built: str = ""


class SlowAndFastManager(AbstractBLLManager):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        # Setup reads the database (a JWT's user, an API key's principal).
        self.built_on = threading.current_thread().name
        super().__init__(*args, **kwargs)

    @custom_route(
        method="GET", path="/slow", output_model=Reply, authentication_type="none"
    )
    def slow(self) -> Reply:
        time.sleep(SLOW_SECONDS)  # a synchronous query that takes its time
        return Reply(thread=threading.current_thread().name)

    @custom_route(
        method="GET", path="/fast", output_model=Reply, authentication_type="none"
    )
    def fast(self) -> Reply:
        return Reply(thread=threading.current_thread().name)

    @custom_route(
        method="GET", path="/coroutine", output_model=Reply, authentication_type="none"
    )
    async def coroutine(self) -> Reply:
        return Reply(thread=threading.current_thread().name, built=self.built_on)


class TestCallOffLoop:
    async def test_a_sync_callable_runs_on_a_worker_thread_with_the_context(self):
        var: contextvars.ContextVar[str] = contextvars.ContextVar("probe")
        var.set("request")
        here = threading.get_ident()
        seen = await call_off_loop(lambda: (threading.get_ident(), var.get()))
        assert seen[0] != here
        assert seen[1] == "request"

    async def test_a_coroutine_function_is_awaited_on_the_loop(self):
        async def on_loop() -> int:
            return threading.get_ident()

        assert runs_on_loop(on_loop)
        assert await call_off_loop(on_loop) == threading.get_ident()

    def test_the_hook_wrapper_is_looked_beneath(self):
        assert not runs_on_loop(SlowAndFastManager.slow)
        assert runs_on_loop(SlowAndFastManager.coroutine)


@pytest.fixture(scope="module")
def app(model_registry: Any) -> FastAPI:
    app = FastAPI()
    app.state.model_registry = model_registry
    router = APIRouter(prefix="/v1/off-loop")
    assert register_custom_routes(router, SlowAndFastManager) == 3
    app.include_router(router)
    return app


class TestCustomRoutes:
    async def test_a_slow_sync_route_does_not_stall_a_concurrent_one(self, app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            finished: List[str] = []

            async def get(path: str) -> httpx.Response:
                response: httpx.Response = await c.get(path)
                finished.append(path)
                return response

            slow = asyncio.ensure_future(get("/v1/off-loop/slow"))
            await asyncio.sleep(0.1)  # the slow call is under way
            started = time.monotonic()
            fast = await get("/v1/off-loop/fast")
            waited = time.monotonic() - started
            assert fast.status_code == 200, fast.text
            assert waited < SLOW_SECONDS / 2, waited
            assert finished == ["/v1/off-loop/fast"]
            assert (await slow).status_code == 200
            assert finished == ["/v1/off-loop/fast", "/v1/off-loop/slow"]

    async def test_a_coroutine_route_runs_on_the_loop(self, app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            response = await c.get("/v1/off-loop/coroutine")
        assert response.status_code == 200, response.text
        assert response.json()["thread"] == threading.current_thread().name

    async def test_a_coroutine_routes_manager_is_built_off_the_loop(self, app):
        """Building the manager authenticates the caller (a database read):
        it runs on a worker thread even when the method runs on the loop."""
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            response = await c.get("/v1/off-loop/coroutine")
        assert response.status_code == 200, response.text
        assert response.json()["built"] not in ("", threading.current_thread().name)


CRUD_HANDLERS = {
    "get_resource",
    "list_resources",
    "create_resource",
    "update_resource",
    "delete_resource",
    "search_resources",
    "batch_update_resources",
    "batch_delete_resources",
}


class TestGeneratedRoutes(ExtensionServerMixin):
    extension_class = EXT_Auth_APIKeys

    def test_crud_handlers_are_run_on_the_threadpool(self, server):
        """FastAPI runs a plain ``def`` endpoint on its threadpool and an
        ``async def`` one on the loop; every CRUD handler calls synchronous
        managers, so none may be a coroutine."""
        routers = generate_routers_from_model_registry(server.app.state.model_registry)
        handlers = [
            route.endpoint
            for router in routers.values()
            for route in router.routes
            if getattr(getattr(route, "endpoint", None), "__name__", "")
            in CRUD_HANDLERS
        ]
        assert {h.__name__ for h in handlers} >= {"get_resource", "list_resources"}
        assert not [h for h in handlers if inspect.iscoroutinefunction(h)]


class _Recorder:
    def __init__(self) -> None:
        self.warnings: List[str] = []

    def warning(self, message: str, *args: Any) -> None:
        self.warnings.append(message % args)


class TestLoopWatchdog:
    async def test_a_stall_is_logged_once_with_the_stack_and_its_length(
        self, monkeypatch
    ):
        recorder = _Recorder()
        monkeypatch.setattr(watchdog_module, "logger", recorder)
        dog = LoopWatchdog(
            asyncio.get_running_loop(), threading.get_ident(), 0.2, 0.05
        ).start()
        try:
            await asyncio.sleep(0.3)
            assert recorder.warnings == []

            def hold_the_loop() -> None:
                time.sleep(0.8)

            hold_the_loop()
            await asyncio.sleep(0.3)
        finally:
            dog.stop()
        stalled, cleared = recorder.warnings
        assert "Event loop stalled" in stalled
        assert "hold_the_loop" in stalled
        assert cleared.startswith("Event loop stall cleared after")
        assert dog.stalls == 1

    async def test_zero_turns_it_off(self, monkeypatch):
        monkeypatch.setattr(
            watchdog_module,
            "env",
            lambda name, default="": "0" if name == "LOOP_STALL_WARN_SECONDS" else "",
        )
        assert watchdog_module.start_loop_watchdog() is None


class _Abilities:
    """An extension's ability as ``@off_loop`` is meant to be used."""

    @classmethod
    @ability("probe_ability")
    @off_loop
    def probe(cls, requester_id: str, label: str = "x") -> Dict[str, Any]:
        """Reads synchronously; awaited by its callers."""
        return {"thread": threading.get_ident(), "who": requester_id, "label": label}


class TestOffLoopDecorator:
    async def test_the_body_runs_on_a_worker_thread_and_the_loop_stays_free(self):
        @off_loop
        def slow() -> int:
            time.sleep(SLOW_SECONDS)  # a synchronous query that takes its time
            return threading.get_ident()

        here = threading.get_ident()
        running = asyncio.ensure_future(slow())
        started = time.monotonic()
        await asyncio.sleep(0.05)  # another request's turn on the loop
        waited = time.monotonic() - started
        assert waited < SLOW_SECONDS / 2, waited
        assert await running != here

    async def test_context_variables_carry_into_the_thread(self):
        var: contextvars.ContextVar[str] = contextvars.ContextVar("off_loop_probe")
        var.set("request")

        @off_loop
        def read() -> str:
            return var.get()

        assert await read() == "request"

    async def test_exceptions_reach_the_awaiting_caller(self):
        @off_loop
        def refuse() -> None:
            raise ValueError("refused")

        with pytest.raises(ValueError, match="refused"):
            await refuse()

    def test_it_is_a_coroutine_function_with_the_functions_signature(self):
        def plain(requester_id: str, limit: int = 3) -> List[str]:
            """Docs kept."""
            return []

        wrapped = off_loop(plain)
        assert inspect.iscoroutinefunction(wrapped)
        assert runs_on_loop(wrapped)
        assert inspect.signature(wrapped) == inspect.signature(plain)
        assert wrapped.__name__ == "plain"
        assert wrapped.__doc__ == "Docs kept."
        assert wrapped.__wrapped__ is plain

    async def test_it_composes_under_ability_and_classmethod(self):
        method = _Abilities.probe
        assert inspect.iscoroutinefunction(method)
        assert list(inspect.signature(method).parameters) == ["requester_id", "label"]
        info = getattr(_Abilities.__dict__["probe"].__func__, "_ability_info")
        assert info["name"] == "probe_ability"
        answer = await method("user-1", label="y")
        assert answer["thread"] != threading.get_ident()
        assert (answer["who"], answer["label"]) == ("user-1", "y")


def test_a_record_is_kept_for_a_request_already_given_up():
    """What a provider has done is recorded even when the client has left:
    a plain ``call_off_loop`` never starts in a cancelled scope."""
    written: List[str] = []

    async def record(how: Any, what: str) -> None:
        with anyio.CancelScope() as request:
            request.cancel()
            await how(written.append, what)

    asyncio.run(record(call_off_loop, "lost"))
    asyncio.run(record(keep_off_loop, "kept"))
    assert written == ["kept"]


def test_a_record_is_kept_when_its_task_is_cancelled():
    """``Task.cancel()``, before the write's thread has started and while it
    runs: the request ends at once, and the record is kept all the same."""

    async def cancelled(at_once: bool) -> List[str]:
        written: List[str] = []
        started, finish = threading.Event(), threading.Event()

        def write() -> None:
            started.set()
            finish.wait(5)
            written.append("kept")

        request = asyncio.create_task(keep_off_loop(write))
        await asyncio.sleep(0)  # it waits for the write, not yet begun
        if not at_once:
            assert await asyncio.to_thread(started.wait, 5)
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request
        assert not written
        finish.set()
        for _ in range(500):
            if written:
                break
            await asyncio.sleep(0.01)
        return written

    assert asyncio.run(cancelled(at_once=True)) == ["kept"]
    assert asyncio.run(cancelled(at_once=False)) == ["kept"]


def _fails_to_write() -> None:
    raise ValueError("a row's private values")


def test_a_failed_write_nobody_waits_for_is_logged(monkeypatch):
    """By its name and the kind of failure, never the failure's text."""
    logged: List[str] = []
    monkeypatch.setattr(
        off_loop_module.logger,
        "error",
        lambda message, *args: logged.append(message % args),
    )

    async def abandoned() -> None:
        request = asyncio.create_task(keep_off_loop(_fails_to_write))
        await asyncio.sleep(0)
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request
        for _ in range(500):
            if logged:
                break
            await asyncio.sleep(0.01)

    asyncio.run(abandoned())
    assert logged == ["_fails_to_write kept no record: ValueError"]


def test_what_is_kept_runs_on_a_worker_thread_and_answers():
    async def kept() -> str:
        return await keep_off_loop(lambda: threading.current_thread().name)

    assert asyncio.run(kept()) != threading.main_thread().name
