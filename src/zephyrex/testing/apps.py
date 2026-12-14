# SPDX-License-Identifier: AGPL-3.0-or-later
"""Apps a test builds for itself, disposed when it is done with them.

An app holds its SQLite files, pooled connections and a cleanup thread until
it is disposed. Built directly with ``instance()`` and dropped, each kept
them for the rest of the worker: the extension boot tests alone built about
190 a run, and a worker ran out of file descriptors (EMFILE), failing every
test after them. A test builds an app through one of these instead; the
suite's guard (``AppBuilds_test``) holds every test module to that.

- ``built_app(**kwargs)``: a context manager around ``instance(**kwargs)``.
- ``boot_alone(extension, tmp_path, prefix)``: an app with one extension,
  its databases under ``tmp_path``; yields the database manager.
- ``build_for(request, **kwargs)``: ``instance(**kwargs)`` disposed at the
  teardown of the fixture or test that owns ``request``, at any scope.
"""

from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

import pytest

from zephyrex.testing import fixtures


def _instance(**kwargs: Any) -> Any:
    from zephyrex.app import instance

    return instance(**kwargs)


@contextmanager
def built_app(**kwargs: Any) -> Iterator[Any]:
    """``instance(**kwargs)``, disposed on the way out, failed or not."""
    app = _instance(**kwargs)
    try:
        yield app
    finally:
        fixtures.dispose_test_app(app)


def build_for(request: pytest.FixtureRequest, **kwargs: Any) -> Any:
    """``instance(**kwargs)``, disposed when ``request``'s fixture or test
    tears down: for a fixture that yields the app or a client of it."""
    app = _instance(**kwargs)
    request.addfinalizer(lambda: fixtures.dispose_test_app(app))
    return app


def build_every_extension(
    request: pytest.FixtureRequest, tmp_path_factory: Any, name: str
) -> Any:
    """An app with every in-framework extension, as ``zephyrex openapi``
    builds it, on a SQLite database of its own named ``name``, for a
    module-scoped fixture. Its environment is kept until ``request`` tears
    down, then restored and the settings read again from it."""
    import os

    from zephyrex.cli.OpenAPI import every_extension
    from zephyrex.lib.Environment import refresh_settings
    from zephyrex.pydantic2.sqlalchemy import prepare_test_registry

    worker = os.environ.get("PYTEST_XDIST_WORKER", "main")
    patch = pytest.MonkeyPatch()
    # Last in, first out: the environment is restored, then the settings
    # read again from it, so no later module sees this one's.
    request.addfinalizer(refresh_settings)
    request.addfinalizer(patch.undo)
    patch.setenv("DATABASE_TYPE", "sqlite")
    patch.setenv("SEED_DATA", "false")
    patch.setenv("VALKEY_URI", "")
    patch.setenv("DATABASE_NAME", f"{name}_{worker}_{os.getpid()}")
    patch.setenv("DATABASE_PATH", str(tmp_path_factory.mktemp(name)))
    refresh_settings()
    prepare_test_registry()
    return build_for(
        request,
        extensions=",".join(every_extension()),
        db_prefix=f"{name}.{worker}.{os.getpid()}",
    )


def boot(
    extension: str, tmp_path: Path, prefix: str, *, migrated_only: bool = False
) -> Any:
    """An app with only ``extension``, its databases under ``tmp_path``.
    The caller disposes it; ``boot_alone`` does that for you."""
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
        return _instance(db_prefix=f"test.{prefix}.{extension}", extensions=extension)


@contextmanager
def boot_alone(
    extension: str, tmp_path: Path, prefix: str, *, migrated_only: bool = False
) -> Iterator[Any]:
    """Boot an app with only ``extension`` and yield its database manager,
    disposing the app on the way out, failed assertion or not."""
    app = boot(extension, tmp_path, prefix, migrated_only=migrated_only)
    try:
        yield app.state.model_registry.DB.manager
    finally:
        fixtures.dispose_test_app(app)
