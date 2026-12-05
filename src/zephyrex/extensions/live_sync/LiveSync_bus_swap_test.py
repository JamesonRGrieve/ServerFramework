# SPDX-License-Identifier: AGPL-3.0-or-later
"""The live-sync hub follows the active event bus: once another bus is set,
the swapped-out one delivers to it no more."""

import asyncio
from dataclasses import dataclass
from typing import List

from pydantic import BaseModel

from zephyrex.extensions.live_sync.BLL_LiveSync import LiveHub, LiveMessageEvent
from zephyrex.logic.EventBus import InMemoryEventBus, set_event_bus


@dataclass
class _Recorded(LiveHub):
    """A hub that records what the bus hands it."""

    def __post_init__(self) -> None:
        self.delivered: List[str] = []

    def deliver(self, message: BaseModel) -> None:
        self.delivered.append(str(getattr(message, "sender", "")))


def test_the_hub_leaves_a_swapped_out_bus() -> None:
    """The hub subscribed on one bus; another is set in its place. Messages
    on the old bus reach it no more; messages on the new one do, once."""
    old, new = InMemoryEventBus(), InMemoryEventBus()
    previous = set_event_bus(old)
    hub = _Recorded()
    try:
        hub._ensure_bus_subscription()
        set_event_bus(new)
        event = LiveMessageEvent(
            user_id="u-1", channel="main", sender="device-1", type="note"
        )
        asyncio.run(old.publish(event))
        assert hub.delivered == []
        asyncio.run(new.publish(event))
        assert hub.delivered == ["device-1"]
    finally:
        following = getattr(hub, "_following", None)
        if following is not None:
            following.stop()
        if previous is not None:
            set_event_bus(previous)
