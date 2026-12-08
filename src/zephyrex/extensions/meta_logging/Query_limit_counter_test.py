# SPDX-License-Identifier: AGPL-3.0-or-later
"""The log-query limit counts people, not the server, and holds when its
counter is down.

Regressions (ext audit N7; InboundSecurity's private ``_get_counter``):
the hook counted ROOT and SYSTEM against the per-person budget, so the
server's own retention and export reads could be refused; and a counter
outage raised its own error out of the hook instead of a decision. Log
reads are security-relevant, so an outage now refuses the query (429)."""

from dataclasses import dataclass
from typing import Any, Iterator, cast

import pytest
from fastapi import HTTPException

import zephyrex.lib.InboundSecurity as inbound
from zephyrex.extensions.meta_logging.BLL_Meta_Logging import (
    META_LOG_QUERY_LIMIT,
    query_rate_limit_hook,
)
from zephyrex.lib.Environment import env
from zephyrex.lib.InboundSecurity import _inmemory_counter
from zephyrex.logic.AbstractLogicManager import (
    AbstractBLLManager,
    HookContext,
    HookTiming,
)


@dataclass
class _Requester:
    id: str


class _QueryManager(AbstractBLLManager[Any]):
    pass


class _DownCounter:
    def incr(self, key: str, window_seconds: int) -> int:
        raise ConnectionError("valkey down")


def _context(requester_id: str) -> HookContext:
    manager = _QueryManager()
    # A stand-in with only the id the hook reads.
    manager.requester = cast(Any, _Requester(id=requester_id))
    return HookContext(
        manager=manager,
        method_name="list",
        args=(),
        kwargs={},
        timing=HookTiming.BEFORE,
    )


@pytest.fixture(autouse=True)
def fresh_counter() -> Iterator[None]:
    _inmemory_counter.reset()
    yield
    _inmemory_counter.reset()


@pytest.mark.parametrize("server", ["ROOT_ID", "SYSTEM_ID"])
def test_the_servers_reads_are_not_counted(server: str) -> None:
    for _ in range(META_LOG_QUERY_LIMIT * 2):
        query_rate_limit_hook(_context(env(server)))


def test_a_person_is_still_counted() -> None:
    for _ in range(META_LOG_QUERY_LIMIT):
        query_rate_limit_hook(_context("user-1"))
    with pytest.raises(HTTPException) as refused:
        query_rate_limit_hook(_context("user-1"))
    assert refused.value.status_code == 429


def test_a_counter_outage_refuses_the_query(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(inbound, "_rate_limit_counter", _DownCounter())
    with pytest.raises(HTTPException) as refused:
        query_rate_limit_hook(_context("user-1"))
    assert refused.value.status_code == 429
