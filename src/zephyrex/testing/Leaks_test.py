# SPDX-License-Identifier: AGPL-3.0-or-later
"""The leak guard sees an undisposed database, and only that."""

import os
import sqlite3
import sys
from pathlib import Path

import pytest

from zephyrex.testing import leaks

pytestmark = pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="reads /proc/self/fd"
)


def test_an_open_connection_is_an_open_file(tmp_path: Path) -> None:
    path = os.path.realpath(tmp_path / "probe.ext.gw9.database.db")
    before = leaks.open_sqlite_files()
    assert before is not None
    connection = sqlite3.connect(path)
    connection.execute("create table t (x)")
    try:
        assert leaks.left_open(before, leaks.open_sqlite_files() or {}, ()) == {path: 1}
    finally:
        connection.close()
    assert leaks.left_open(before, leaks.open_sqlite_files() or {}, ()) == {}


def test_a_held_connection_counts_until_closed(tmp_path: Path) -> None:
    """module_leaks collects before it reports (an unreferenced connection
    closes on collection), so what still counts is what something holds."""
    path = os.path.realpath(tmp_path / "probe.ext.gw9.database.db")
    before = leaks.open_sqlite_files()
    held = sqlite3.connect(path)
    held.execute("create table t (x)")
    try:
        assert leaks.module_leaks(before) == {path: 1}
    finally:
        held.close()
    assert leaks.module_leaks(before) == {}


def test_left_open_counts_growth_and_spares_session_apps() -> None:
    before = {"/w/test.ai_agents.gw1.database.db": 2, "/w/test.gw1.database.db": 4}
    after = {
        "/w/test.ai_agents.gw1.database.db": 5,  # 3 more: a second app
        "/w/test.gw1.database.db": 9,  # the session server's pool grew
        "/w/mock.gw1.database.db": 2,  # the session mock server, built now
        "/w/test.email.gw1.database.db": 1,  # a new app left open
        "/w/test.metadata.gw1.database.db": 1,
    }
    del after["/w/test.metadata.gw1.database.db"]
    assert leaks.left_open(before, after, leaks.session_prefixes("gw1")) == {
        "/w/test.ai_agents.gw1.database.db": 3,
        "/w/test.email.gw1.database.db": 1,
    }


def test_the_message_names_each_file() -> None:
    text = leaks.describe({"/w/b.db": 2, "/w/a.db": 1})
    assert "left 3 SQLite descriptors open" in text
    assert text.index("1 on /w/a.db") < text.index("2 on /w/b.db")
    assert "threads: " in text


def test_a_thread_is_named_with_the_function_it_runs():
    import threading

    from zephyrex.testing.leaks import _thread_label

    def reopen_the_pool():
        pass

    thread = threading.Thread(target=reopen_the_pool)
    assert _thread_label(thread).endswith(
        "Leaks_test.test_a_thread_is_named_with_the_function_it_runs"
        ".<locals>.reopen_the_pool)"
    )
    assert _thread_label(threading.main_thread()) == "MainThread"


class _Held:
    pass


_GLOBAL_HOLDER = {"held": _Held()}


def test_owners_follow_a_held_object_to_the_module_global():
    from zephyrex.testing.leaks import owners

    chains = owners(_GLOBAL_HOLDER["held"])
    assert any(
        chain.endswith(f"module {__name__}.'_GLOBAL_HOLDER'") for chain in chains
    ), chains
    assert "dict['held']" in " ".join(chains)


def test_owners_never_name_a_module_for_an_unrelated_object():
    """sys.modules also holds non-modules (typing.re) whose __dict__ is a new
    object on each access: their dicts' ids were reused by later objects,
    which the walk then called "module typing.re"."""
    from zephyrex.testing.leaks import owners

    held = [_Held()]
    chains = owners(held[0])
    assert not any("typing.re" in chain for chain in chains), chains
    assert not any("typing.io" in chain for chain in chains), chains


def test_owners_skip_the_objects_own_cycle():
    """A bound method of an object, kept in a cache in the object's own
    attributes (a SQLAlchemy Engine's _compiled_cache and its size_alert),
    is a cycle, not an owner."""
    from zephyrex.testing.leaks import owners

    class Cache(dict):
        pass

    class Engine:
        def alert(self):
            pass

    engine = Engine()
    engine.cache = Cache(alert=engine.alert)
    chains = owners(engine)
    # The walk stops at the cache instead of going on through the engine's
    # own attribute dict (dict['cache']) and back to the engine.
    assert not any("dict['cache']" in chain for chain in chains), chains
    assert any(chain.endswith("(no outside holder)") for chain in chains), chains
