# SPDX-License-Identifier: AGPL-3.0-or-later
"""Every bundled extension boots on its own and gets every table its models
define. Extensions without migrations used to boot with none of their tables
(the create_all fallback ran before the models existed), and several could not
boot alone at all; nothing noticed because nothing booted them individually."""

import os
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

import pytest
from sqlalchemy import inspect as sa_inspect

from zephyrex.testing import fixtures

EXTENSIONS_DIR = Path(__file__).resolve().parent
BUNDLED_EXTENSIONS = sorted(
    {
        path.parent.name
        for path in EXTENSIONS_DIR.glob("*/EXT_*.py")
        if not path.name.endswith("_test.py")
    }
)


def boot(
    extension: str, tmp_path: Path, prefix: str, *, migrated_only: bool = False
) -> Any:
    """An app with only ``extension``, its databases under ``tmp_path``."""
    from zephyrex.app import instance
    from zephyrex.pydantic2.sqlalchemy import prepare_test_registry

    tmp_path.mkdir(parents=True, exist_ok=True)
    with pytest.MonkeyPatch.context() as env_patch:
        env_patch.setenv("DATABASE_PATH", str(tmp_path))
        if migrated_only:
            env_patch.setattr(
                "zephyrex.database.migrations.Migration."
                "UNMIGRATED_ALLOWED_ENVIRONMENTS",
                frozenset(),
            )
        prepare_test_registry()
        return instance(db_prefix=f"test.{prefix}.{extension}", extensions=extension)


@contextmanager
def boot_alone(
    extension: str, tmp_path: Path, prefix: str, *, migrated_only: bool = False
) -> Iterator[Any]:
    """Boot an app with only ``extension`` and yield its database manager.

    The app is disposed on the way out, failed assertion or not: each holds
    its SQLite files and pooled connections, and a run boots two per bundled
    extension. Left open they ran a worker out of file descriptors (EMFILE),
    failing every test after them on it."""
    app = boot(extension, tmp_path, prefix, migrated_only=migrated_only)
    try:
        yield app.state.model_registry.DB.manager
    finally:
        fixtures.dispose_test_app(app)


def test_a_booted_app_is_disposed_even_when_its_check_fails(tmp_path, monkeypatch):
    disposed = []
    dispose = fixtures.dispose_test_app

    def spy(app: Any) -> None:
        disposed.append(app)
        dispose(app)

    monkeypatch.setattr(fixtures, "dispose_test_app", spy)
    with pytest.raises(AssertionError, match="check failed"):
        with boot_alone("meta_logging", tmp_path, "boot"):
            assert disposed == []
            raise AssertionError("check failed")
    assert len(disposed) == 1


def open_descriptors() -> int:
    return len(os.listdir("/proc/self/fd"))


@pytest.mark.skipif(
    not os.path.isdir("/proc/self/fd"), reason="counts descriptors through /proc"
)
def test_boots_leave_no_descriptors_open(tmp_path):
    """Booted apps left open hold descriptors (the leak this guards); boots
    through boot_alone end with the descriptors they started with, give or
    take a little for the logging and interpreter caches they touch."""
    SLACK = 4
    with boot_alone("meta_logging", tmp_path / "warm", "fdwarm"):
        pass

    before = open_descriptors()
    leaked = [
        boot("meta_logging", tmp_path / f"open{i}", f"fdopen{i}") for i in range(4)
    ]
    held = open_descriptors() - before
    for app in leaked:
        fixtures.dispose_test_app(app)
    assert held > SLACK, f"4 open apps held only {held} descriptors: probe is blind"

    before = open_descriptors()
    for index in range(8):
        with boot_alone("meta_logging", tmp_path / f"closed{index}", f"fd{index}"):
            pass
    assert open_descriptors() - before <= SLACK


@pytest.mark.parametrize("extension", BUNDLED_EXTENSIONS)
def test_extension_boots_alone_with_all_its_tables(extension, tmp_path):
    with boot_alone(extension, tmp_path, "boot") as db_manager:
        in_database = set(sa_inspect(db_manager._setup_engine).get_table_names())
        owned = {
            name
            for name, table in db_manager.Base.metadata.tables.items()
            if table.info.get("extension") == extension
        }
    assert owned <= in_database, f"missing tables: {sorted(owned - in_database)}"


@pytest.mark.parametrize("extension", BUNDLED_EXTENSIONS)
def test_extension_boots_alone_where_tables_need_migrations(extension, tmp_path):
    """Booted as staging or production would (no local/ci exemption), every bundled extension
    boots: one that owns tables ships migrations, one that owns none needs none (fb6bbaa1 refused
    auth_api_keys, auth_marketplace, auth_merge, auth_notifications, auth_privacy and billing).
    Its migrations make each table with every column its model has, since nothing else makes
    them outside local and ci."""
    with boot_alone(extension, tmp_path, "prodboot", migrated_only=True) as db_manager:
        inspector = sa_inspect(db_manager._setup_engine)
        in_database = set(inspector.get_table_names())
        owned = {
            name: table
            for name, table in db_manager.Base.metadata.tables.items()
            if table.info.get("extension") == extension
        }
        migrated = {
            name: {column["name"] for column in inspector.get_columns(name)}
            for name in owned
            if name in in_database
        }
    assert (
        set(owned) <= in_database
    ), f"missing tables: {sorted(set(owned) - in_database)}"
    for name, table in owned.items():
        modelled = {column.name for column in table.columns}
        assert (
            modelled <= migrated[name]
        ), f"{name} lacks columns: {sorted(modelled - migrated[name])}"
