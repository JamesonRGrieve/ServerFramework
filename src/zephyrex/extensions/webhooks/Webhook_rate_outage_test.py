# SPDX-License-Identifier: AGPL-3.0-or-later
"""The webhook rate gate counts through InboundSecurity's public
``within_limit`` and, being a traffic gate, lets a delivery through when
the counter is down: each delivery is still signature- and replay-checked."""

import pytest

import zephyrex.lib.InboundSecurity as inbound
from zephyrex.extensions.webhooks.EP_Webhooks import (
    _WEBHOOK_COUNT,
    _enforce_webhook_rate,
)
from zephyrex.lib.InboundSecurity import _inmemory_counter


class _DownCounter:
    def incr(self, key: str, window_seconds: int) -> int:
        raise ConnectionError("valkey down")


def test_a_counter_outage_lets_a_delivery_through(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(inbound, "_rate_limit_counter", _DownCounter())
    assert _enforce_webhook_rate("billing", "stripe", "192.0.2.1") is True


def test_a_provider_over_its_budget_is_refused() -> None:
    _inmemory_counter.reset()
    try:
        for _ in range(_WEBHOOK_COUNT):
            assert _enforce_webhook_rate("billing", "outage-test", "192.0.2.9")
        assert not _enforce_webhook_rate("billing", "outage-test", "192.0.2.9")
    finally:
        _inmemory_counter.reset()
