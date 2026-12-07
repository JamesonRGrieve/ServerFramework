# SPDX-License-Identifier: AGPL-3.0-or-later
"""env.py builds no DatabaseManager of its own when one is handed in, and
disposes any it does build.

Alembic executes env.py afresh for every migration run (core, then each
extension), so its module-global manager was always None and each run
built a DatabaseManager (on PostgreSQL a setup engine and a connection
for pool sizing) just to read a Base it then replaced with the model
registry's; none was ever disposed. A boot of N extensions kept N + 1."""

import os
import traceback
from typing import Any, List

import pytest

from zephyrex.database.DatabaseManager import DatabaseManager

ENV_PY = os.path.join("migrations", "env.py")


def _from_env_py() -> bool:
    return any(frame.filename.endswith(ENV_PY) for frame in traceback.extract_stack())


@pytest.fixture
def env_managers(monkeypatch: Any) -> Any:
    """The managers env.py builds, and those of them disposed."""
    built: List[Any] = []
    disposed: List[Any] = []
    init, dispose_all = DatabaseManager.__init__, DatabaseManager.dispose_all

    def recording_init(self, *args: Any, **kwargs: Any) -> None:
        init(self, *args, **kwargs)
        if _from_env_py():
            built.append(self)

    def recording_dispose_all(self, *args: Any, **kwargs: Any) -> Any:
        disposed.append(self)
        return dispose_all(self, *args, **kwargs)

    monkeypatch.setattr(DatabaseManager, "__init__", recording_init)
    monkeypatch.setattr(DatabaseManager, "dispose_all", recording_dispose_all)
    return built, disposed


@pytest.mark.migration
@pytest.mark.real
def test_a_boot_s_migration_runs_build_no_manager(
    request: Any, tmp_path: Any, monkeypatch: Any, env_managers: Any
) -> None:
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path))
    monkeypatch.setenv("DATABASE_TYPE", "sqlite")
    monkeypatch.setenv("DATABASE_NAME", "database")
    monkeypatch.setenv("RUN_MIGRATIONS", "true")
    from zephyrex.lib import Environment as _env_mod

    monkeypatch.setattr(_env_mod.settings, "DATABASE_TYPE", "sqlite", raising=False)
    monkeypatch.setattr(_env_mod.settings, "DATABASE_NAME", "database", raising=False)
    from zephyrex.pydantic2.sqlalchemy import prepare_test_registry
    from zephyrex.testing.apps import build_for

    prepare_test_registry()
    worker_id = os.environ.get("PYTEST_XDIST_WORKER", "main")
    build_for(request, db_prefix=f"test.envmgr.{worker_id}", extensions="email")

    built, _ = env_managers
    assert built == [], f"env.py built {len(built)} DatabaseManager(s)"


@pytest.mark.migration
@pytest.mark.real
def test_a_manager_env_py_builds_is_disposed(
    migration_manager: Any, env_managers: Any
) -> None:
    """Without a registry handed in (a bare MigrationManager), env.py may
    build its own manager; it closes it when the run ends, however it ends."""
    try:
        migration_manager.run_alembic_command("upgrade", "head")
    except Exception:
        pass  # env.py refuses a run without a registry; the manager still goes.
    built, disposed = env_managers
    assert all(
        any(m is d for d in disposed) for m in built
    ), f"{len(built)} built, {len(disposed)} disposed"
