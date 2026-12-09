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
from zephyrex.database.migrations.Migration import migration_lock_path


def test_the_lock_is_in_the_temp_dir_and_not_the_source_tree(tmp_path):
    src = tmp_path / "checkout" / "src"
    path = migration_lock_path(src, "test.payment.gw0.database")
    assert path.parent == Path(tempfile.gettempdir())
    assert not path.is_relative_to(src)
    assert path.name.endswith(".test.payment.gw0.database.lock")


def test_the_lock_is_keyed_by_checkout_and_database(tmp_path):
    one, other = tmp_path / "one" / "src", tmp_path / "other" / "src"
    assert migration_lock_path(one, "db") == migration_lock_path(one, "db")
    assert migration_lock_path(one, "db") != migration_lock_path(other, "db")
    assert migration_lock_path(one, "db") != migration_lock_path(one, "db2")


class _RecordingLock:
    """Records where the run takes its lock, then refuses it: the run
    returns before it migrates anything."""

    taken: List[Path] = []

    def __init__(self, path: Any, timeout: float = -1) -> None:
        self.path = Path(path)

    def acquire(self) -> None:
        _RecordingLock.taken.append(self.path)
        raise Timeout(str(self.path))


def test_a_run_takes_its_lock_outside_the_source_tree(migration_manager, monkeypatch):
    monkeypatch.setattr(_RecordingLock, "taken", [])
    monkeypatch.setattr(migration_module, "FileLock", _RecordingLock)
    src = Path(migration_manager.paths["src_dir"])
    before = set(src.glob(".migration.*"))

    assert migration_manager.run_all_migrations("upgrade") is False

    (taken,) = _RecordingLock.taken
    db_name = migration_manager.db_info["name"]
    assert taken == migration_lock_path(src, db_name)
    assert not taken.is_relative_to(src)
    assert set(src.glob(".migration.*")) == before
