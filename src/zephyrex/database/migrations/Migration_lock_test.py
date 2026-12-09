# SPDX-License-Identifier: AGPL-3.0-or-later
"""The migration lock lives in the system temp directory, never the source
tree (2026-12-09).

``run_all_migrations`` serialises the workers that migrate one database
with a file lock. It used to sit at ``src_dir/.migration.<db>.lock``, so
every test or boot run left one file per database in the checkout (55 in
one gate's worktree). It is now under ``tempfile.gettempdir()``, keyed as
before by the checkout and the database."""

import tempfile
from pathlib import Path
from typing import Any, List

from filelock import Timeout

import zephyrex.database.migrations.Migration as migration_module


def _lock_path(src: Path, db_name: str) -> Path:
    """``migration_lock_path``, looked up at call time: on a checkout without
    it, only the tests that name it fail, not the whole module."""
    return Path(getattr(migration_module, "migration_lock_path")(src, db_name))


def test_the_lock_is_in_the_temp_dir_and_not_the_source_tree(tmp_path):
    src = tmp_path / "checkout" / "src"
    path = _lock_path(src, "test.payment.gw0.database")
    assert path.parent == Path(tempfile.gettempdir())
    assert not path.is_relative_to(src)
    assert path.name.endswith(".test.payment.gw0.database.lock")


def test_the_lock_is_keyed_by_checkout_and_database(tmp_path):
    one, other = tmp_path / "one" / "src", tmp_path / "other" / "src"
    assert _lock_path(one, "db") == _lock_path(one, "db")
    assert _lock_path(one, "db") != _lock_path(other, "db")
    assert _lock_path(one, "db") != _lock_path(one, "db2")


class _RecordingLock:
    """Creates the lock file where the run asks for it, as a real FileLock
    does, records the place, then refuses the lock: the run returns before
    it migrates anything."""

    taken: List[Path] = []

    def __init__(self, path: Any, timeout: float = -1) -> None:
        self.path = Path(path)

    def acquire(self) -> None:
        self.path.touch()
        _RecordingLock.taken.append(self.path)
        raise Timeout(str(self.path))


def test_a_run_takes_its_lock_outside_the_source_tree(migration_manager, monkeypatch):
    monkeypatch.setattr(_RecordingLock, "taken", [])
    monkeypatch.setattr(migration_module, "FileLock", _RecordingLock)
    src = Path(migration_manager.paths["src_dir"])
    before = set(src.glob(".migration.*"))

    assert migration_manager.run_all_migrations("upgrade") is False

    (taken,) = _RecordingLock.taken
    try:
        # The observable fact first: the source tree gains no lock file,
        # and the lock the run takes is not in it.
        assert set(src.glob(".migration.*")) == before
        assert not taken.is_relative_to(src), f"the run locks inside src: {taken}"
        assert taken == _lock_path(src, migration_manager.db_info["name"])
    finally:
        taken.unlink(missing_ok=True)
