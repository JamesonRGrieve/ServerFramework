# SPDX-License-Identifier: AGPL-3.0-or-later
"""Which SQLite files a test module left open.

An app that is never disposed keeps its engines, and their pooled
connections keep the app's SQLite files open for the rest of the worker:
5 to 9 descriptors and tens of megabytes per app. A worker that drops a few
hundred of them runs out of descriptors (EMFILE) or memory, and every test
after that fails for reasons that have nothing to do with it. The fixture
in ``zephyrex.testing.fixtures`` compares the open files before and after
each module, so the module that leaks is the one that fails.
"""

import gc
import os
import threading
from typing import Dict, Iterable, List, Optional

_SQLITE_SUFFIXES = (
    ".db",
    ".db-wal",
    ".db-shm",
    ".db-journal",
    ".sqlite",
    ".sqlite3",
)


def worker() -> str:
    return os.environ.get("PYTEST_XDIST_WORKER", "main")


def session_prefixes(worker_id: str) -> tuple:
    """Database file name prefixes of the apps that live for the whole worker:
    the session-scoped ``server`` and ``mock_server`` fixtures."""
    return (f"test.{worker_id}.", f"mock.{worker_id}.")


def open_sqlite_files(fd_dir: str = "/proc/self/fd") -> Optional[Dict[str, int]]:
    """Each SQLite file this process holds open, with how many descriptors
    it holds on it; None where descriptors cannot be listed (not Linux)."""
    try:
        names = os.listdir(fd_dir)
    except OSError:
        return None
    counts: Dict[str, int] = {}
    for name in names:
        try:
            target = os.readlink(os.path.join(fd_dir, name))
        except OSError:
            continue
        if target.endswith(_SQLITE_SUFFIXES):
            counts[target] = counts.get(target, 0) + 1
    return counts


def left_open(
    before: Dict[str, int], after: Dict[str, int], keep: Iterable[str]
) -> Dict[str, int]:
    """The descriptors ``after`` holds beyond ``before``, by file, leaving out
    files whose names start with one of ``keep``."""
    prefixes = tuple(keep)
    grown = {
        path: count - before.get(path, 0)
        for path, count in after.items()
        if count > before.get(path, 0)
    }
    return {
        path: extra
        for path, extra in grown.items()
        if not os.path.basename(path).startswith(prefixes)
    }


def module_leaks(before: Optional[Dict[str, int]]) -> Dict[str, int]:
    """What the module that started at ``before`` left open. Connections no
    longer referenced close on collection, so a first sighting is checked
    again after a collection before it counts."""
    if before is None:
        return {}
    keep = session_prefixes(worker())
    after = open_sqlite_files()
    if after is None or not left_open(before, after, keep):
        return {}
    gc.collect()
    after = open_sqlite_files() or {}
    return left_open(before, after, keep)


def holders(leaked: Dict[str, int]) -> List[str]:
    """The live SQLAlchemy engines on the leaked files, with their pools'
    state, and the threads running: what still holds them."""
    try:
        from sqlalchemy.engine import Engine
    except ImportError:  # pragma: no cover
        return []
    names = {os.path.basename(path).split("-")[0] for path in leaked}
    found = []
    for engine in [o for o in gc.get_objects() if isinstance(o, Engine)]:
        database = os.path.basename(str(engine.url.database or ""))
        if database in names:
            found.append(f"  engine {database} pool: {engine.pool.status()}")
    found.append(
        "  threads: "
        + ", ".join(sorted(_thread_label(t) for t in threading.enumerate()))
    )
    return found


def _thread_label(thread: threading.Thread) -> str:
    """A thread's name with the function it runs, where it has one: an
    unnamed thread is only "Thread-N" otherwise."""
    target = getattr(thread, "_target", None)
    if target is None:
        return thread.name
    owner = getattr(target, "__self__", None)
    where = getattr(target, "__module__", None) or type(owner).__module__
    what = getattr(target, "__qualname__", None) or repr(target)
    return f"{thread.name} ({where}.{what})"


def describe(leaked: Dict[str, int]) -> str:
    total = sum(leaked.values())
    lines = [f"  {count} on {path}" for path, count in sorted(leaked.items())]
    return (
        f"this module left {total} SQLite descriptors open: an app or engine "
        "it built was not disposed. Build apps through zephyrex.testing.apps "
        "(built_app, build_for, boot_alone) or dispose them with "
        "zephyrex.testing.fixtures.dispose_test_app.\n"
        + "\n".join(lines + holders(leaked))
    )
