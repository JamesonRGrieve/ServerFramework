# SPDX-License-Identifier: AGPL-3.0-or-later
"""A revoked session's cached validity: deleted with retries, and the
revocation marked every time, so a cached "valid" that outlives a failed
delete is still refused (SF Logic's auth reads ``session_revoked``)."""

from typing import Any, List, Optional

import pytest

import zephyrex.logic.AbstractLogicManager as logic_manager
import zephyrex.logic.SessionRevocation as revocation
from zephyrex.extensions.auth_session import BLL_Session
from zephyrex.extensions.auth_session.BLL_Session import (
    INVALIDATION_RETRY_DELAYS_SECONDS,
    _invalidate_session_cache,
)


class _Cache:
    """An entity cache whose deletes answer from ``answers`` in turn."""

    def __init__(self, *answers: Any) -> None:
        self.answers = list(answers)
        self.deletes: List[str] = []

    async def invalidate(
        self, table: str, entity_id: str, old: Optional[dict] = None
    ) -> Optional[bool]:
        self.deletes.append(entity_id)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        result: Optional[bool] = answer
        return result


@pytest.fixture
def marked(monkeypatch: pytest.MonkeyPatch) -> List[str]:
    calls: List[str] = []
    monkeypatch.setattr(revocation, "mark_session_revoked", calls.append)
    return calls


@pytest.fixture
def slept(monkeypatch: pytest.MonkeyPatch) -> List[float]:
    waits: List[float] = []
    monkeypatch.setattr(BLL_Session.time, "sleep", waits.append)
    return waits


def _with_cache(monkeypatch: pytest.MonkeyPatch, cache: Optional[_Cache]) -> None:
    monkeypatch.setattr(logic_manager, "get_entity_cache", lambda: cache)


def test_a_delete_that_succeeds_is_made_once(monkeypatch, marked, slept):
    cache = _Cache(True)
    _with_cache(monkeypatch, cache)
    _invalidate_session_cache("key-1")
    assert cache.deletes == ["key-1"]
    assert slept == []
    assert marked == ["key-1"]


def test_a_failing_delete_is_retried_with_backoff(monkeypatch, marked, slept):
    cache = _Cache(False, RuntimeError("valkey timeout"), True)
    _with_cache(monkeypatch, cache)
    _invalidate_session_cache("key-2")
    assert cache.deletes == ["key-2"] * 3
    assert slept == list(INVALIDATION_RETRY_DELAYS_SECONDS[:2])
    assert marked == ["key-2"]


def test_a_delete_that_never_succeeds_stops_after_the_retries(
    monkeypatch, marked, slept
):
    attempts = 1 + len(INVALIDATION_RETRY_DELAYS_SECONDS)
    cache = _Cache(*([False] * attempts))
    _with_cache(monkeypatch, cache)
    _invalidate_session_cache("key-3")
    assert len(cache.deletes) == attempts
    assert slept == list(INVALIDATION_RETRY_DELAYS_SECONDS)
    # The mark stands for the entry the delete could not remove.
    assert marked == ["key-3"]


def test_a_cache_that_does_not_say_is_taken_at_its_word(monkeypatch, marked, slept):
    cache = _Cache(None)
    _with_cache(monkeypatch, cache)
    _invalidate_session_cache("key-4")
    assert cache.deletes == ["key-4"]
    assert slept == []


def test_every_revocation_is_marked_even_without_a_cache(monkeypatch, marked, slept):
    _with_cache(monkeypatch, None)
    _invalidate_session_cache("key-5")
    _invalidate_session_cache("key-6")
    assert marked == ["key-5", "key-6"]


def test_no_key_marks_nothing(monkeypatch, marked, slept):
    cache = _Cache()
    _with_cache(monkeypatch, cache)
    _invalidate_session_cache(None)
    _invalidate_session_cache("")
    assert (marked, cache.deletes) == ([], [])
