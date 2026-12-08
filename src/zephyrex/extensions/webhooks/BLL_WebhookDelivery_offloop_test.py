# SPDX-License-Identifier: AGPL-3.0-or-later
"""Webhook delivery's database steps run off the event loop: a slow
database (listing what is due, claiming it, reading its subscription,
recording the outcome) never holds every other request on the loop. The
HTTP send stays a coroutine on the loop."""

from __future__ import annotations

import time
from types import SimpleNamespace
from typing import Any, List

from zephyrex.extensions.webhooks import BLL_WebhookDelivery as module
from zephyrex.logic.BLL_Providers_offloop_test import ticks_during

STEP = 0.3


class Column:
    """Stands in for a model column in the due-list's filters."""

    def __eq__(self, other: object) -> bool:
        return True

    __hash__ = object.__hash__

    def __le__(self, other: object) -> bool:
        return True

    def is_(self, other: object) -> bool:
        return True


class SlowManager:
    def __init__(self, **_: Any) -> None:
        pass

    @classmethod
    def as_root(cls, model_registry: Any, **_: Any) -> "SlowManager":
        return cls()

    def list(self, **_: Any) -> List[Any]:
        time.sleep(STEP)
        return [SimpleNamespace(id="d1", attempts=0)]


async def test_a_slow_database_does_not_stall_delivery(monkeypatch):
    steps: List[str] = []

    def slow(name: str, result: Any) -> Any:
        def step(*_: Any, **__: Any) -> Any:
            time.sleep(STEP)
            steps.append(name)
            return result

        return step

    sent: List[str] = []

    async def post(url: str, *, content: bytes, headers: dict) -> Any:
        sent.append(url)
        return SimpleNamespace(status_code=204)

    monkeypatch.setattr(module, "WebhookDeliveryManager", SlowManager)
    column = Column()
    monkeypatch.setattr(
        module,
        "WebhookDeliveryModel",
        SimpleNamespace(
            DB=lambda base: SimpleNamespace(
                status=column, next_attempt_at=column, deleted_at=column
            )
        ),
    )
    monkeypatch.setattr(module, "_claim", slow("claim", True))
    monkeypatch.setattr(
        module, "_prepared", slow("prepare", ("https://hooks.example/x", b"{}", {}))
    )
    monkeypatch.setattr(module, "_record", slow("record", None))
    registry = SimpleNamespace(DB=SimpleNamespace(manager=SimpleNamespace(Base=None)))

    sent_count, ticks = await ticks_during(module.deliver_due(registry, post))

    assert sent_count == 1 and sent == ["https://hooks.example/x"]
    assert steps == ["claim", "prepare", "record"]
    # Four 0.3 s database steps: on the loop the 50 ms ticker could not run.
    assert ticks >= 15
