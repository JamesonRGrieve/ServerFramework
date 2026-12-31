# SPDX-License-Identifier: AGPL-3.0-or-later
"""The monitor that wakes agents on their schedules, timers and tasks.

``InvocationMonitorService`` polls the enabled ``schedule`` and ``timer``
triggers and fires those that are due, most urgent first: each firing is an
:class:`InvocationInstanceModel` run by the :class:`AgentTurnExecutor`, and
then the trigger's next firing is worked out. A timer with
``interval_seconds=300`` wakes its agent every five minutes; a one-shot task
fires once, at its ``due_at``. ``event`` triggers are fired by what they
listen to (a conversation message), never by the poller.

The monitor is ``once_per_server``: one worker fires every due trigger, and
another takes over when it stops or dies. (Triggers used to be sharded by a
hash of their id, modulo ``UVICORN_WORKERS``, against a worker number hashed
from its host and process ids. Two workers could draw the same number, so
their shard fired twice and the shards nobody drew never fired.)
"""

from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional

from croniter import croniter
from fastapi import HTTPException

from zephyrex.database.AbstractDatabaseEntity import live_reads
from zephyrex.extensions.ai_agents.AgentTurnExecutor import (
    AgentTurnExecutor,
    fire_turn,
)
from zephyrex.extensions.ai_agents.BLL_AI_Agents import InvocationTriggerManager
from zephyrex.lib.Logging import logger
from zephyrex.lib.OffLoop import call_off_loop
from zephyrex.logic.AbstractService import AbstractService

# How often the monitor looks for due triggers; a trigger's own schedule
# decides how often its agent wakes.
DEFAULT_POLL_INTERVAL_SECONDS = 60
POLLED_TYPES = ("timer", "schedule")


def as_utc(value: datetime) -> datetime:
    """A naive timestamp (SQLite drops the zone) read as UTC."""
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


class InvocationMonitorService(AbstractService):
    """Fires due triggers, as ``requester_id`` (ROOT, to see every agent's);
    each turn acts as its agent's owner. One worker per server fires them."""

    once_per_server = True

    def __init__(
        self,
        requester_id: str,
        model_registry: Optional[Any] = None,
        interval_seconds: int = DEFAULT_POLL_INTERVAL_SECONDS,
        executor_factory: Optional[Callable[[], AgentTurnExecutor]] = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(
            requester_id=requester_id, interval_seconds=interval_seconds, **kwargs
        )
        self.model_registry = model_registry
        # A caller may run turns through another executor (a different model
        # transport); by default each runs over its agent's rotation.
        self._executor_factory = executor_factory

    def _triggers(self) -> InvocationTriggerManager:
        return InvocationTriggerManager(
            requester_id=self.requester_id, model_registry=self.model_registry
        )

    async def update(self) -> None:
        """Fire every due trigger, most urgent first. The
        database work (the scan, each trigger's bookkeeping) runs on a
        worker thread: every pass would otherwise hold the event loop, and
        every request on this worker, for as long as it takes."""
        now = datetime.now(timezone.utc)
        due = await call_off_loop(self._due, now)
        for trigger in due_triggers_first(due, now):
            try:
                await self._fire(trigger, now)
            except HTTPException as refused:
                # The agent is gone, or its owner may no longer run it: the
                # trigger can never fire again, so it stops.
                logger.warning(
                    "Disabling invocation trigger %s: %s", trigger.id, refused.detail
                )
                await self._record(trigger.id, enabled=False)
            except Exception:  # one trigger's failure must not stop the sweep
                logger.exception("Failed firing invocation trigger %s", trigger.id)
                # Not retried every poll: it next fires when it is next due.
                await self._record(trigger.id, **self._after_firing(trigger, now))

    def _due(self, now: datetime) -> List[Any]:
        """The polled triggers that are due."""
        triggers = self._triggers()
        # The monitor reads as ROOT, whose reads otherwise include deleted
        # triggers; an event trigger is never polled, so it is left out in
        # the query.
        with live_reads():
            polled = triggers.list(
                enabled=True,
                filters=[triggers.DB.invocation_type.in_(POLLED_TYPES)],
            )
        return [trigger for trigger in polled if self._is_due(trigger, now)]

    async def _record(self, trigger_id: str, **fields: Any) -> None:
        """A trigger's bookkeeping, written on a worker thread."""
        triggers = await call_off_loop(self._triggers)
        await call_off_loop(triggers.record, trigger_id, **fields)

    def _is_due(self, trigger: Any, now: datetime) -> bool:
        """A trigger with a next firing is due once it has passed. A timer
        without one fires now; a schedule without one is given its next
        tick, and waits for it."""
        if trigger.next_fire_at is not None:
            return as_utc(trigger.next_fire_at) <= now
        if trigger.invocation_type == "timer":
            return True
        self._triggers().record(
            trigger.id, next_fire_at=croniter(trigger.cron, now).get_next(datetime)
        )
        return False

    async def _fire(self, trigger: Any, now: datetime) -> None:
        """A turn for the trigger, its agent's owner's; then the trigger's
        bookkeeping and next firing."""
        await fire_turn(
            self.model_registry,
            trigger.agent_id,
            trigger.invocation_payload,
            trigger_id=trigger.id,
            executor=(
                self._executor_factory() if self._executor_factory is not None else None
            ),
        )
        await self._record(trigger.id, **self._after_firing(trigger, now))

    @staticmethod
    def _after_firing(trigger: Any, now: datetime) -> Dict[str, Any]:
        """The bookkeeping, and next firing, of a trigger that fired ``now``."""
        changes: Dict[str, Any] = {
            "last_fired_at": now,
            "fire_count": trigger.fire_count + 1,
        }
        if trigger.invocation_type == "schedule":
            changes["next_fire_at"] = croniter(trigger.cron, now).get_next(datetime)
        elif trigger.one_shot:
            changes["enabled"] = False
        else:
            changes["next_fire_at"] = now + timedelta(seconds=trigger.interval_seconds)
        return changes


def due_triggers_first(triggers: List[Any], now: datetime) -> List[Any]:
    """``triggers`` most urgent first, then soonest due."""
    return sorted(triggers, key=lambda t: (t.priority, as_utc(t.next_fire_at or now)))
