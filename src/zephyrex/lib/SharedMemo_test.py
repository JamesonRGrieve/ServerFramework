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


# --- signed values (SECURITY: an unsigned value is never unpickled) --------

_EXECUTED: list = []


def _record_call(marker: str) -> str:
    _EXECUTED.append(marker)
    return marker


class _Payload:
    """What an attacker with write access to Valkey would store: unpickling
    it calls ``_record_call``."""

    def __reduce__(self):
        return (_record_call, ("unpickled",))


def _written_by_another(memo: SharedMemo, store: _LocalStore, key: str, raw) -> None:
    store.set(memo._key(key), raw)


def test_an_unsigned_value_is_a_miss_and_never_unpickled(caplog):
    import pickle

    _EXECUTED.clear()
    store = _LocalStore()
    memo = SharedMemo("signed-probe", client=store)
    _written_by_another(memo, store, "k", pickle.dumps(_Payload()))
    assert memo.get("k", "miss") == "miss"
    assert memo.get_or_build("k", lambda: "rebuilt") == "rebuilt"
    assert _EXECUTED == []


def test_a_forged_signature_is_a_miss():
    import pickle

    _EXECUTED.clear()
    store = _LocalStore()
    memo = SharedMemo("forged-probe", client=store)
    payload = pickle.dumps(_Payload())
    _written_by_another(memo, store, "k", b"\0" * 32 + b"p" + payload)
    assert memo.get("k", "miss") == "miss"
    assert _EXECUTED == []


def test_a_tampered_value_is_a_miss():
    store = _LocalStore()
    memo = SharedMemo("tampered-probe", client=store)
    memo.set("k", {"turn": 1})
    stored = store.get(memo._key("k"))
    store.set(memo._key("k"), stored[:-1] + b"9")
    assert memo.get("k", "miss") == "miss"


def test_a_signed_value_cannot_be_moved_to_another_key():
    store = _LocalStore()
    memo = SharedMemo("moved-probe", client=store)
    memo.set("public", {"role": "guest"})
    store.set(memo._key("private"), store.get(memo._key("public")))
    assert memo.get("private", "miss") == "miss"


def test_a_signed_pickled_value_round_trips():
    one, two = _workers()
    value = {"ids": (1, 2), 3: {"nested"}}
    one.set("k", value)
    assert two.get("k") == value


def test_a_json_value_round_trips_without_pickle(monkeypatch):
    import zephyrex.lib.SharedMemo as shared_memo

    class _NoPickle:
        def dumps(self, *args, **kwargs):
            raise AssertionError("pickle used for a JSON value")

        loads = dumps

    one, two = _workers()
    monkeypatch.setattr(shared_memo, "pickle", _NoPickle())
    value = {"turn": 1, "names": ["a", "b"], "score": 1.5, "done": None}
    one.set("k", value)
    assert two.get("k") == value


def test_a_jwt_secret_change_empties_the_memo(monkeypatch):
    from zephyrex.lib import Environment

    one, two = _workers()
    one.set("k", "before")
    monkeypatch.setattr(Environment.settings, "JWT_SECRET", "rotated-secret-value")
    assert two.get("k", "miss") == "miss"
