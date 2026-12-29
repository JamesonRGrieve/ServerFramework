# SPDX-License-Identifier: AGPL-3.0-or-later
"""How many calls each provider instance has in flight, and the queue for it.

An instance whose ``max_in_flight`` setting is a positive whole number is
sent at most that many calls at once by this process; the rest wait, first
come first served, or by the instance's ``priorities`` setting
(``RequestPriority``). A call that is cancelled while it waits (its request
ended, its task was cancelled) leaves the queue and is never sent. With a
``queue_timeout_seconds`` setting, a call that has waited that long gives up
with a ``TransientExternalError``, so the rotation moves on to its next
instance. Without ``max_in_flight`` (the default) nothing is limited.

The limit is per process: N workers send up to N times the limit.

Every call the rotation sends to an instance passes here
(``BLL_Providers._drive_rotation`` and ``_adrive_rotation``), from a worker
thread or the event loop, so the counts are kept under a thread lock and a
waiter is woken whichever side it waits on."""

from __future__ import annotations

import asyncio
import threading
import time
import weakref
from bisect import insort
from typing import Any, AsyncIterator, Callable, Dict, List, Optional, Tuple

from zephyrex.lib.Logging import logger
from zephyrex.logic.RequestPriority import (
    DEFAULT_PRIORITY,
    PRIORITIES,
    STEP_SECONDS,
    Rules,
    rules_from,
)

MAX_IN_FLIGHT = "max_in_flight"
QUEUE_TIMEOUT_SECONDS = "queue_timeout_seconds"


class _Waiter:
    """One queued call: ``granted`` once a slot is handed to it (under the
    gate's lock), then ``wake`` tells it so on its own thread or loop.
    ``turn`` orders the queue: when it came, later by ``STEP_SECONDS`` for
    each step its priority is behind the first."""

    __slots__ = ("granted", "wake", "turn")

    def __init__(self, wake: Callable[[], None], priority: int) -> None:
        self.granted = False
        self.wake = wake
        self.turn = time.monotonic() + priority * STEP_SECONDS


class Gate:
    """One instance's slots: at most ``limit`` calls hold one at a time."""

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self.in_flight = 0
        # In the order they go: by turn, and by arrival for the same turn.
        self._waiters: List[_Waiter] = []
        self._lock = threading.Lock()

    @property
    def waiting(self) -> int:
        with self._lock:
            return len(self._waiters)

    def has_room(self) -> bool:
        with self._lock:
            return self.in_flight < self.limit and not self._waiters

    def _try_take(self) -> bool:
        if self.in_flight < self.limit and not self._waiters:
            self.in_flight += 1
            return True
        return False

    def _queue(self, wake: Callable[[], None], priority: int) -> _Waiter:
        """A new waiter in its place in the queue (under the lock)."""
        waiter = _Waiter(wake, priority)
        insort(self._waiters, waiter, key=lambda queued: queued.turn)
        return waiter

    def release(self) -> None:
        """Hand the slot to the waiter whose turn is next, or free it."""
        with self._lock:
            while self._waiters:
                waiter = self._waiters.pop(0)
                waiter.granted = True
                try:
                    waiter.wake()
                    return
                except RuntimeError:  # its loop has closed: nobody to wake
                    waiter.granted = False
            self.in_flight -= 1

    def _leave(self, waiter: _Waiter) -> None:
        """A waiter that stops waiting: out of the queue, or, when a slot
        reached it first, that slot passed on."""
        with self._lock:
            if not waiter.granted:
                try:
                    self._waiters.remove(waiter)
                except ValueError:
                    pass
                return
        self.release()

    async def acquire(
        self, timeout: Optional[float] = None, priority: int = DEFAULT_PRIORITY
    ) -> None:
        loop = asyncio.get_running_loop()
        arrived: asyncio.Future[None] = loop.create_future()

        def wake() -> None:
            loop.call_soon_threadsafe(_resolve, arrived)

        with self._lock:
            if self._try_take():
                return
            waiter = self._queue(wake, priority)
        try:
            async with asyncio.timeout(timeout):
                await arrived
        except BaseException:
            self._leave(waiter)
            raise

    def acquire_blocking(
        self, timeout: Optional[float] = None, priority: int = DEFAULT_PRIORITY
    ) -> bool:
        """For a synchronous caller: True once a slot is held, False when
        ``timeout`` passed first."""
        event = threading.Event()
        with self._lock:
            if self._try_take():
                return True
            waiter = self._queue(event.set, priority)
        if event.wait(timeout):
            return True
        with self._lock:
            if waiter.granted:  # a slot arrived as the wait ran out
                return True
        self._leave(waiter)
        return False


def _resolve(future: "asyncio.Future[None]") -> None:
    if not future.done():
        future.set_result(None)


_gates: Dict[str, Gate] = {}
_gates_lock = threading.Lock()


def gate_for(instance_id: Optional[str], limit: Optional[int]) -> Optional[Gate]:
    """The gate for ``instance_id`` at ``limit``, or None when it has none.
    A changed limit applies from now on; calls already in flight count."""
    if instance_id is None:
        return None
    key = str(instance_id)
    with _gates_lock:
        if not limit:
            _gates.pop(key, None)
            return None
        gate = _gates.get(key)
        if gate is None:
            gate = _gates[key] = Gate(limit)
        elif gate.limit != limit:
            with gate._lock:
                gate.limit = limit
        return gate


def saturated(instance_id: str) -> bool:
    """Whether a call to ``instance_id`` would have to wait now."""
    gate = _gates.get(str(instance_id))
    return gate is not None and not gate.has_room()


# How long this process trusts its copy of the three settings. A write through
# ProviderInstanceSettingManager in this process clears it at once
# (forget_limits); one made by another worker applies within this long.
CACHE_SECONDS = 30.0

# Per app registry: when the settings were read, and every instance's
# values of them ({instance id: {key: value}}). Most apps set neither, so a
# call costs a dictionary lookup, not a query.
_limits_cache: Dict[int, Tuple[float, Dict[str, Dict[str, str]]]] = {}
_limits_lock = threading.Lock()


def forget_limits() -> None:
    """Drop the cached settings: the next call reads them again."""
    with _limits_lock:
        _limits_cache.clear()


def _settings_table(registry: Any) -> Dict[str, Dict[str, str]]:
    now = time.monotonic()
    with _limits_lock:
        cached = _limits_cache.get(id(registry))
    if cached is not None and now - cached[0] < CACHE_SECONDS:
        return cached[1]
    table = _read_settings(registry)
    with _limits_lock:
        _limits_cache[id(registry)] = (now, table)
    return table


def _read_settings(registry: Any) -> Dict[str, Dict[str, str]]:
    """Every live instance's values of the settings, in one read per key."""
    from zephyrex.lib.Environment import env
    from zephyrex.lib.SecretEncryption import decrypt_secret
    from zephyrex.logic.BLL_Providers import ProviderInstanceSettingModel

    table: Dict[str, Dict[str, str]] = {}
    db = ProviderInstanceSettingModel.DB(registry.DB.manager.Base)
    for key in (MAX_IN_FLIGHT, QUEUE_TIMEOUT_SECONDS, PRIORITIES):
        for row in db.list(
            requester_id=env("ROOT_ID"),
            model_registry=registry,
            return_type="dto",
            override_dto=ProviderInstanceSettingModel,
            key=key,
            deleted_at=None,
        ):
            if row.value is None:
                continue
            value = decrypt_secret(str(row.value)) if row.write_only else str(row.value)
            table.setdefault(str(row.provider_instance_id), {})[key] = value
    return table


def limits_of(
    registry: Any, provider_instance: Any
) -> "tuple[Optional[int], Optional[float]]":
    """``provider_instance``'s ``max_in_flight`` and
    ``queue_timeout_seconds`` in ``registry``'s app, from the cached
    settings: (None, None) when it has no limit or they cannot be read."""
    instance_id = getattr(provider_instance, "id", None)
    if registry is None or instance_id is None:
        return None, None
    try:
        values = _settings_table(registry).get(str(instance_id), {})
    except Exception as exc:  # noqa: BLE001 - unreadable settings: no limit
        logger.debug(f"in-flight limit unreadable, none applied: {exc}")
        return None, None
    return limits_from(values)


def priorities_of(registry: Any, provider_instance: Any) -> Rules:
    """``provider_instance``'s rules for who goes first, from the cached
    settings: none when it has none or they cannot be read."""
    instance_id = getattr(provider_instance, "id", None)
    if registry is None or instance_id is None:
        return {}
    try:
        raw = _settings_table(registry).get(str(instance_id), {}).get(PRIORITIES)
    except Exception as exc:  # noqa: BLE001 - unreadable settings: no order
        logger.debug(f"priorities unreadable, none applied: {exc}")
        return {}
    team_id = getattr(provider_instance, "team_id", None)
    return rules_from(raw, None if team_id is None else str(team_id))


def limits_from(values: Any) -> "tuple[Optional[int], Optional[float]]":
    """The limit and queue timeout ``values`` (a mapping of the two keys)
    give: (None, None) unless ``max_in_flight`` is a positive whole number;
    a timeout that is not a positive number is none."""
    limit = _positive(values.get(MAX_IN_FLIGHT), int)
    if limit is None:
        return None, None
    return int(limit), _positive(values.get(QUEUE_TIMEOUT_SECONDS), float)


def _positive(raw: Any, kind: Callable[[str], Any]) -> Optional[Any]:
    if raw is None or not str(raw).strip():
        return None
    try:
        value = kind(str(raw).strip())
    except ValueError:
        logger.warning(
            f"ignoring a provider instance setting that is not a number: {raw!r}"
        )
        return None
    return value if value > 0 else None


class _Slot:
    """A held slot, released once however the call ends."""

    def __init__(self, gate: Gate) -> None:
        self._gate: Optional[Gate] = gate
        self._lock = threading.Lock()

    def release(self) -> None:
        with self._lock:
            gate, self._gate = self._gate, None
        if gate is not None:
            gate.release()


class HeldStream:
    """A streamed answer that keeps its instance's slot until it has been
    read to the end, closed, or dropped: the upstream is busy until then."""

    def __init__(self, stream: Any, slot: _Slot) -> None:
        self._stream = stream
        self._slot = slot
        self._finalizer = weakref.finalize(self, slot.release)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._stream, name)

    async def __aiter__(self) -> AsyncIterator[Any]:
        try:
            async for item in self._stream:
                yield item
        finally:
            self._slot.release()


def held(result: Any, slot: _Slot) -> Any:
    """``result`` with the slot released: now for an answer, or when the
    stream it is has finished."""
    if hasattr(result, "__aiter__") and not isinstance(result, (str, bytes, dict)):
        return HeldStream(result, slot)
    slot.release()
    return result


def slot_of(gate: Gate) -> _Slot:
    return _Slot(gate)
