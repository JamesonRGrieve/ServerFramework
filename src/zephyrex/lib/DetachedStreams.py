# SPDX-License-Identifier: AGPL-3.0-or-later
"""Detached streams: a long run (a model's reply, an agent) that runs as a
server task, not tied to the request that began it.

A client makes two requests: one begins the run and returns at once, the
other follows its frames. Dropping the follower has no effect on the work,
and on reconnecting the result is there (rpg-ai's turns, the operator,
2026-11-23). Stop is its own call::

    turns = DetachedStreams("ai_chat.turn", heartbeat=": ping\\n\\n")

    run_id = await turns.begin(chat_id, requester_id, run)   # None: one runs
    return StreamingResponse(turns.follow(chat_id, requester_id, start))
    await turns.stop(chat_id, requester_id)                  # True: stopped
    state = await turns.now(chat_id, requester_id)           # id, done, count

- ``run`` is called once, as a task of its own; it returns the run's frames
  as an async iterator (or an awaitable of one). Each frame is kept, in
  order; frames equal to the heartbeat are not.
- A follower replays the frames from any index, then follows live, with a
  heartbeat in every pause of ``heartbeat_seconds``, until the run ends.
- One run at a time per (owner, key). A finished run stays readable for
  ``keep_seconds`` so a late reconnect still finds it; a new ``begin``
  replaces it.
- A run that raises ends with ``on_error(error)``'s frame; a stopped one
  with ``on_stop``'s (when given).

Shared across workers when the framework is wired to Valkey (``VALKEY_URI``;
``set_detached_streams_client`` is called at boot): a run's state is a hash,
its frames a list, one channel wakes its followers and another stops it, so
the worker running a run and the one a follower lands on need not be the
same. The worker running a run beats every ``beat_seconds``; a run whose
worker went silent for ``silent_seconds`` (it died) is ended with
``on_error(DetachedStreamLost())``'s frame. Without Valkey (one worker, a
test, a CLI) runs stay in this process.

The run is a task created from the caller's context, so the request-session
scope hands the sessions it opens (and those of its ``to_thread`` workers) to
the run, which closes them when it ends (``database/RequestSessions``).

Call it from async code on the app's event loop (an async route). The shared
Valkey client is used on its home loop only; anywhere else a one-off client
with the same settings is used and closed (``ValkeyHomeLoop``).
"""

from __future__ import annotations

import asyncio
import inspect
import time
import uuid
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, Dict, Optional, Set, Tuple, Union, cast

from zephyrex.lib.Logging import logger

#: How long a finished run's frames stay readable for a reconnect.
KEEP_SECONDS = 900.0
#: How often a follower gets the heartbeat while no frame comes.
HEARTBEAT_SECONDS = 15.0
#: How long a running run's keys live in Valkey before they are taken as abandoned.
RUNNING_SECONDS = 6 * 3600.0
#: A running run whose worker has not beaten for this long is taken as lost (the worker died).
SILENT_SECONDS = 120.0
#: How often the worker running a run says it is alive, frames or not.
BEAT_SECONDS = 15.0
#: How long a worker waits on the stop channel between beats.
STOP_POLL_SECONDS = 1.0
#: How long the claim that makes ``begin`` one-at-a-time lives (a worker dying mid-begin frees it).
CLAIM_SECONDS = 10

RunFrames = Union[AsyncIterator[str], Awaitable[AsyncIterator[str]]]

_client: Any = None


def set_detached_streams_client(client: Any) -> None:
    """Install the framework's async Valkey client (None: in process). Called
    by ``EXT_DatabaseMemory.wire_framework_backends()``."""
    global _client
    _client = client


def get_detached_streams_client() -> Any:
    """The installed Valkey client, or None."""
    return _client


class DetachedStreamLost(Exception):
    """The worker running a detached stream stopped before the run finished."""


@dataclass(frozen=True)
class RunState:
    """Where a run is: its id, whether it has finished, how many frames it
    has, its stage (``stage_of``'s last answer) and when it began (epoch
    seconds)."""

    id: str
    done: bool
    count: int
    stage: Optional[str]
    started_at: float


def _text(value: Any) -> str:
    return value.decode() if isinstance(value, (bytes, bytearray)) else str(value)


# ---- in process ----------------------------------------------------------------------


class _LocalRun:
    """One run's frames, in order, and whether it has finished."""

    def __init__(self, stage: Optional[str]) -> None:
        self.id = str(uuid.uuid4())
        self.frames: list[str] = []
        self.done = False
        self.finished_at: Optional[float] = None
        self.started_at = time.time()
        self.stage = stage
        self.task: Optional["asyncio.Task[Any]"] = None
        self._changed = asyncio.Event()

    def state(self) -> RunState:
        return RunState(
            self.id, self.done, len(self.frames), self.stage, self.started_at
        )

    def add(self, frame: str) -> None:
        self.frames.append(frame)
        self._wake()

    def finish(self) -> None:
        self.done = True
        self.finished_at = time.monotonic()
        self._wake()

    def _wake(self) -> None:
        changed, self._changed = self._changed, asyncio.Event()
        changed.set()


# ---- the registry ----------------------------------------------------------------------


class DetachedStreams:
    """See the module doc. ``namespace`` keeps one use's runs apart from
    another's (in Valkey too); each use makes one instance at import."""

    def __init__(
        self,
        namespace: str,
        *,
        keep_seconds: float = KEEP_SECONDS,
        heartbeat: str = ": heartbeat\n\n",
        heartbeat_seconds: float = HEARTBEAT_SECONDS,
        on_error: Optional[Callable[[BaseException], str]] = None,
        on_stop: Optional[str] = None,
        stage_of: Optional[Callable[[str], Optional[str]]] = None,
        initial_stage: Optional[str] = None,
        running_seconds: float = RUNNING_SECONDS,
        silent_seconds: float = SILENT_SECONDS,
        beat_seconds: float = BEAT_SECONDS,
        client: Any = None,
    ) -> None:
        self.namespace = namespace
        self.keep_seconds = keep_seconds
        self.heartbeat = heartbeat
        self.heartbeat_seconds = heartbeat_seconds
        self.on_error = on_error
        self.on_stop = on_stop
        self.stage_of = stage_of
        self.initial_stage = initial_stage
        self.running_seconds = running_seconds
        self.silent_seconds = silent_seconds
        self.beat_seconds = beat_seconds
        self._explicit_client = client
        self._local: Dict[Tuple[str, str], _LocalRun] = {}
        # Running tasks (runs and their stop listeners), held so none is collected mid-run.
        self._tasks: Set["asyncio.Task[Any]"] = set()

    # ---- public API ------------------------------------------------------------------

    async def begin(
        self, key: str, owner: str, run: Callable[[], RunFrames]
    ) -> Optional[str]:
        """Begin ``run`` as a server task; its id, or None while the owner's
        run on ``key`` is still running."""
        client = self._shared()
        if client is None:
            return self._begin_local(key, owner, run)
        return await self._begin_shared(client, key, owner, run)

    async def follow(
        self, key: str, owner: str, from_index: int = 0
    ) -> AsyncGenerator[str, None]:
        """The run's frames from ``from_index``, then each as it comes, the
        heartbeat in any pause, until the run ends. Nothing when there is
        no run (``now`` tells the two apart)."""
        client = self._shared()
        if client is None:
            async for frame in self._follow_local(key, owner, from_index):
                yield frame
            return
        async with self._connection(client) as here:
            async for frame in self._follow_shared(here, key, owner, from_index):
                yield frame

    async def stop(self, key: str, owner: str) -> bool:
        """Interrupt the owner's running run on ``key``; False when none runs."""
        client = self._shared()
        if client is None:
            found = self._local_run(key, owner)
            if found is None or found.done or found.task is None:
                return False
            found.task.cancel()
            return True
        async with self._connection(client) as here:
            state = await self._now_shared(here, key, owner)
            if state is None or state.done:
                return False
            return bool(await here.publish(self._stop_channel(state.id), "1"))

    async def now(self, key: str, owner: str) -> Optional[RunState]:
        """The owner's run on ``key``, running or finished (until its keep
        window ends), or None."""
        client = self._shared()
        if client is None:
            found = self._local_run(key, owner)
            return None if found is None else found.state()
        async with self._connection(client) as here:
            return await self._now_shared(here, key, owner)

    # ---- the run itself ---------------------------------------------------------------

    def _spawn(self, body: Awaitable[Any]) -> "asyncio.Task[Any]":
        # Created from the caller's context: the request-session scope makes
        # the run the owner of every session it opens.
        task = asyncio.ensure_future(body)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def _drive(
        self, run: Callable[[], RunFrames], add: Callable[[str], Awaitable[None]]
    ) -> None:
        """Run ``run``, handing each kept frame to ``add``, ending a failed
        run with its error frame and a stopped one with the stop frame."""
        frames: Optional[AsyncIterator[str]] = None
        try:
            produced = run()
            frames = cast(
                AsyncIterator[str],
                await produced if inspect.isawaitable(produced) else produced,
            )
            async for frame in frames:
                if frame != self.heartbeat:
                    await add(frame)
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if current is not None:
                current.uncancel()
            if self.on_stop is not None:
                await add(self.on_stop)
        except Exception as error:  # a failed run says so to its followers, then ends
            logger.info("Detached stream %s failed: %r", self.namespace, error)
            if self.on_error is not None:
                await add(self.on_error(error))
        finally:
            closing = getattr(frames, "aclose", None)
            if closing is not None:
                try:
                    await closing()
                except (
                    Exception
                ):  # noqa: BLE001 - the stream's own cleanup never stops the end
                    pass

    def _stage(self, frame: str) -> Optional[str]:
        if self.stage_of is None:
            return None
        try:
            return self.stage_of(frame)
        except (
            Exception
        ):  # noqa: BLE001 - a frame it cannot read leaves the stage as it was
            return None

    # ---- in process -------------------------------------------------------------------

    def _local_run(self, key: str, owner: str) -> Optional[_LocalRun]:
        now = time.monotonic()
        for held, run in list(self._local.items()):
            if (
                run.done
                and run.finished_at is not None
                and now - run.finished_at > self.keep_seconds
            ):
                del self._local[held]
        return self._local.get((owner, key))

    def _begin_local(
        self, key: str, owner: str, run: Callable[[], RunFrames]
    ) -> Optional[str]:
        running = self._local_run(key, owner)
        if running is not None and not running.done:
            return None
        local = _LocalRun(self.initial_stage)
        self._local[(owner, key)] = local

        async def add(frame: str) -> None:
            stage = self._stage(frame)
            if stage:
                local.stage = stage
            local.add(frame)

        async def body() -> None:
            try:
                await self._drive(run, add)
            finally:
                local.finish()

        local.task = self._spawn(body())
        return local.id

    async def _follow_local(
        self, key: str, owner: str, from_index: int
    ) -> AsyncIterator[str]:
        local = self._local_run(key, owner)
        if local is None:
            return
        index = max(0, from_index)
        while True:
            while index < len(local.frames):
                yield local.frames[index]
                index += 1
            if local.done:
                return
            changed = local._changed
            try:
                await asyncio.wait_for(changed.wait(), timeout=self.heartbeat_seconds)
            except TimeoutError:
                yield self.heartbeat

    # ---- shared (Valkey) --------------------------------------------------------------

    def _shared(self) -> Any:
        return self._explicit_client if self._explicit_client is not None else _client

    @asynccontextmanager
    async def _connection(self, client: Any) -> AsyncIterator[Any]:
        """The shared client on its home loop; elsewhere a one-off client
        with its settings, closed afterwards (``ValkeyHomeLoop``)."""
        from zephyrex.extensions.database_memory.ValkeyHomeLoop import (
            _close,
            _one_off_client,
            get_home_loop,
        )

        home = get_home_loop()
        if home is None or home is asyncio.get_running_loop() or home.is_closed():
            yield client
            return
        one_off = _one_off_client(client)
        if one_off is None:
            yield client
            return
        try:
            yield one_off
        finally:
            await _close(one_off)

    def _prefix(self) -> str:
        return f"zx:detached:{self.namespace}"

    def _owner_key(self, owner: str, key: str) -> str:
        return f"{self._prefix()}:of:{owner}:{key}"

    def _state_key(self, run_id: str) -> str:
        return f"{self._prefix()}:run:{run_id}"

    def _frames_key(self, run_id: str) -> str:
        return f"{self._prefix()}:frames:{run_id}"

    def _wake_channel(self, run_id: str) -> str:
        return f"{self._prefix()}:wake:{run_id}"

    def _stop_channel(self, run_id: str) -> str:
        return f"{self._prefix()}:stop:{run_id}"

    async def _now_shared(
        self, client: Any, key: str, owner: str
    ) -> Optional[RunState]:
        raw_id = await client.get(self._owner_key(owner, key))
        if not raw_id:
            return None
        run_id = _text(raw_id)
        state_key = self._state_key(run_id)
        state = {
            _text(k): _text(v)
            for k, v in (await client.hgetall(state_key) or {}).items()
        }
        if not state:
            return None
        if (
            state.get("done") != "1"
            and time.time() - float(state.get("beat") or 0.0) > self.silent_seconds
        ):
            # Its worker died mid-run: ended with the lost frame, by whichever
            # caller sees it first (hsetnx), so the frame goes in once.
            if await client.hsetnx(state_key, "lost_at", str(time.time())):
                if state.get("lost"):
                    await client.rpush(self._frames_key(run_id), state["lost"])
                await self._finish_shared(client, run_id, self._owner_key(owner, key))
            state["done"] = "1"
        count = int(await client.llen(self._frames_key(run_id)))
        return RunState(
            id=run_id,
            done=state.get("done") == "1",
            count=count,
            stage=state.get("stage") or None,
            started_at=float(state.get("started_at") or 0.0),
        )

    async def _finish_shared(self, client: Any, run_id: str, owner_key: str) -> None:
        await client.hset(
            self._state_key(run_id),
            mapping={"done": "1", "finished_at": str(time.time())},
        )
        held = [self._state_key(run_id), self._frames_key(run_id)]
        # The owner's pointer only while it still names this run: a run taken
        # as lost may finish after the owner began another.
        if _text(await client.get(owner_key) or b"") == run_id:
            held.append(owner_key)
        for name in held:
            await client.expire(name, max(1, int(self.keep_seconds)))
        await client.publish(self._wake_channel(run_id), "1")

    async def _begin_shared(
        self, client: Any, key: str, owner: str, run: Callable[[], RunFrames]
    ) -> Optional[str]:
        owner_key = self._owner_key(owner, key)
        run_id = str(uuid.uuid4())
        state_key = self._state_key(run_id)
        async with self._connection(client) as here:
            claim = f"{owner_key}:claim"
            if not await here.set(claim, "1", nx=True, ex=CLAIM_SECONDS):
                return None
            try:
                running = await self._now_shared(here, key, owner)
                if running is not None and not running.done:
                    return None
                now = str(time.time())
                state = {"id": run_id, "started_at": now, "beat": now, "done": "0"}
                if self.initial_stage:
                    state["stage"] = self.initial_stage
                if self.on_error is not None:
                    state["lost"] = self.on_error(DetachedStreamLost())
                await here.hset(state_key, mapping=state)
                await here.expire(state_key, int(self.running_seconds))
                await here.set(owner_key, run_id, ex=int(self.running_seconds))
            finally:
                await here.delete(claim)
        self._spawn(self._run_shared(client, run_id, owner_key, run))
        return run_id

    async def _run_shared(
        self, client: Any, run_id: str, owner_key: str, run: Callable[[], RunFrames]
    ) -> None:
        """The run on this worker, with its stop listener and beat."""
        async with self._connection(client) as here:
            state_key = self._state_key(run_id)
            frames_key = self._frames_key(run_id)

            async def add(frame: str) -> None:
                fields = {"beat": str(time.time())}
                stage = self._stage(frame)
                if stage:
                    fields["stage"] = stage
                await here.rpush(frames_key, frame)
                await here.expire(frames_key, int(self.running_seconds))
                await here.hset(state_key, mapping=fields)
                await here.publish(self._wake_channel(run_id), "1")

            work = asyncio.ensure_future(self._drive(run, add))
            listener = self._spawn(self._listen_for_stop(here, run_id, work))
            try:
                await work
            finally:
                listener.cancel()
                await self._finish_shared(here, run_id, owner_key)

    async def _listen_for_stop(
        self, client: Any, run_id: str, work: "asyncio.Future[Any]"
    ) -> None:
        """Stop is asked of any worker; the one running the run listens for
        it, and beats while the run goes on, frames or not."""
        listening = client.pubsub()
        await listening.subscribe(self._stop_channel(run_id))
        beat = time.monotonic()
        try:
            while not work.done():
                asked = await listening.get_message(
                    ignore_subscribe_messages=True,
                    timeout=min(STOP_POLL_SECONDS, self.beat_seconds),
                )
                if asked is not None:
                    work.cancel()
                    return
                if time.monotonic() - beat >= self.beat_seconds and not work.done():
                    beat = time.monotonic()
                    await client.hset(
                        self._state_key(run_id), mapping={"beat": str(time.time())}
                    )
        finally:
            try:
                await listening.unsubscribe(self._stop_channel(run_id))
                await listening.aclose()
            except (
                Exception
            ):  # noqa: BLE001 - a closed connection's cleanup never ends the run badly
                pass

    async def _follow_shared(
        self, client: Any, key: str, owner: str, from_index: int
    ) -> AsyncIterator[str]:
        state = await self._now_shared(client, key, owner)
        if state is None:
            return
        run_id = state.id
        frames_key = self._frames_key(run_id)
        index = max(0, from_index)
        listening = client.pubsub()
        # Listening before reading, so a frame added between the read and the wait still wakes it.
        await listening.subscribe(self._wake_channel(run_id))
        try:
            while True:
                for frame in await client.lrange(frames_key, index, -1):
                    yield _text(frame)
                    index += 1
                done = (
                    _text(await client.hget(self._state_key(run_id), "done") or b"")
                    == "1"
                )
                if done:
                    for frame in await client.lrange(frames_key, index, -1):
                        yield _text(frame)
                        index += 1
                    return
                woken = await listening.get_message(
                    ignore_subscribe_messages=True, timeout=self.heartbeat_seconds
                )
                if woken is None:
                    yield self.heartbeat
                    # A run whose worker died is ended by the next reader.
                    await self._now_shared(client, key, owner)
        finally:
            try:
                await listening.unsubscribe(self._wake_channel(run_id))
                await listening.aclose()
            except (
                Exception
            ):  # noqa: BLE001 - a closed connection's cleanup never ends the follow badly
                pass
