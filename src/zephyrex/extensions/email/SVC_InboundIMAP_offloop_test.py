# SPDX-License-Identifier: AGPL-3.0-or-later
"""The inbound mailbox poller's database steps run off the event loop:
listing the polled mailboxes and reading a mailbox's settings never hold
every other request on the loop while the database is slow."""

from __future__ import annotations

import time
from types import SimpleNamespace
from typing import Any, List

from zephyrex.extensions.email import SVC_InboundIMAP as module
from zephyrex.extensions.email.InboundIMAP import InboundConfigError
from zephyrex.logic.BLL_Providers_offloop_test import ticks_during

STEP = 0.5


async def test_a_slow_database_does_not_stall_the_poller(monkeypatch):
    steps: List[str] = []

    def polled(registry: Any):
        time.sleep(STEP)
        steps.append("list")
        return iter([(object, SimpleNamespace(id="i1"))])

    def config(provider: Any, instance: Any) -> Any:
        time.sleep(STEP)
        steps.append("config")
        raise InboundConfigError("no host")

    monkeypatch.setattr(module, "polled_instances", polled)
    monkeypatch.setattr(module, "mailbox_config", config)
    service = module.InboundIMAPService(requester_id="system", model_registry=None)

    _, ticks = await ticks_during(service.update())

    assert steps == ["list", "config"]
    assert ticks >= 12  # On the loop, the 50 ms ticker could not have run.
