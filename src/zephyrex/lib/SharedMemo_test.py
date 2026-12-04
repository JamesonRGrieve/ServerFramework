# SPDX-License-Identifier: AGPL-3.0-or-later
"""A value built in one worker is read by the others; one build per key at a
time; invalidate() reaches every worker (rpg-ai, 2026-12-04)."""

from __future__ import annotations

import threading
import time

from zephyrex.lib.SharedMemo import SharedMemo, _LocalStore


def _workers(n: int = 2, **kwargs):
    shared = _LocalStore()  # stands in for Valkey: one store, many workers
    return [SharedMemo("ctx", client=shared, **kwargs) for _ in range(n)]


def test_a_value_built_in_one_worker_is_read_in_another():
    one, two = _workers()
    built = []
    one.get_or_build("round-1", lambda: built.append(1) or {"turn": 1})
    assert two.get_or_build("round-1", lambda: built.append(2) or {}) == {"turn": 1}
    assert built == [1]


def test_concurrent_askers_build_once():
    memos = _workers(4)
    builds = []

    def build():
        builds.append(1)
        time.sleep(0.2)
        return "value"

    results = []
    threads = [
        threading.Thread(target=lambda m=m: results.append(m.get_or_build("k", build)))
        for m in memos
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(5)
    assert results == ["value"] * 4
    assert len(builds) == 1


def test_invalidate_reaches_the_other_workers():
    one, two = _workers(generation_refresh=0)
    one.set("k", "old")
    assert two.get("k") == "old"
    one.invalidate()
    assert one.get("k") is None and two.get("k") is None


def test_values_expire():
    (memo,) = _workers(1)
    memo.set("k", "v", ttl=0.05)
    time.sleep(0.1)
    assert memo.get("k", "gone") == "gone"


def test_without_valkey_the_memo_is_per_process(monkeypatch):
    from zephyrex.lib import Environment

    monkeypatch.setattr(Environment.settings, "VALKEY_URI", "")
    memo = SharedMemo("local-probe")
    assert memo.get_or_build("k", lambda: 41 + 1) == 42
    assert memo.get_or_build("k", lambda: 0) == 42


class _BrokenValkey:
    def __getattr__(self, name):
        def fail(*args, **kwargs):
            raise ConnectionError("valkey down")

        return fail


def test_a_failing_valkey_still_answers():
    memo = SharedMemo("broken-probe", client=_BrokenValkey())
    assert memo.get_or_build("k", lambda: "built") == "built"
