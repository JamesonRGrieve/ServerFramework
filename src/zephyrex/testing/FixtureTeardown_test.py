# SPDX-License-Identifier: AGPL-3.0-or-later
"""Every app a shared fixture builds is disposed when it goes out of scope,
and every app builder gives each xdist worker its own database."""

from typing import Any, Iterator, List, cast

import pytest

from zephyrex.database.DatabaseManager import DatabaseManager
from zephyrex.testing import factories


@pytest.fixture
def disposed(monkeypatch: pytest.MonkeyPatch) -> Iterator[List[Any]]:
    """Record every ``dispose_all``; requested before the app fixture, so it
    is torn down after it and checks that the app was disposed."""
    calls: List[Any] = []
    real_dispose_all = DatabaseManager.dispose_all

    def recording_dispose_all(self: DatabaseManager) -> None:
        calls.append(self)
        real_dispose_all(self)

    monkeypatch.setattr(DatabaseManager, "dispose_all", recording_dispose_all)
    expected: List[Any] = []
    yield expected
    assert calls == expected, "the fixture left its app's engines open"


def test_isolated_server_is_disposed(disposed: List[Any], isolated_server: Any) -> None:
    disposed.append(isolated_server.app.state.model_registry.database_manager)


def test_every_isolated_extension_server_is_disposed(
    disposed: List[Any], isolated_extension_server: Any
) -> None:
    for extensions in ("meta_logging", "email"):
        client = isolated_extension_server(extensions)
        disposed.append(client.app.state.model_registry.database_manager)


def test_extension_server_database_is_per_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    built: List[str] = []

    def fake_instance(db_prefix: str, extensions: str) -> Any:
        built.append(db_prefix)
        return object()

    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw7")
    monkeypatch.setattr("zephyrex.app.instance", fake_instance)
    monkeypatch.setattr(factories, "TestClient", lambda app: app)
    factories.create_test_extension_server(["email", "metadata"])
    factories.create_test_extension_server("email,metadata")
    assert built == ["test.email.gw7", "test.email.gw7"]


def test_extension_app_is_disposed_with_its_module(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pathlib import Path
    from types import SimpleNamespace

    from zephyrex.extensions.conftest import extension_app_lifetime

    calls: List[Any] = []
    real_dispose_all = DatabaseManager.dispose_all

    def recording_dispose_all(self: DatabaseManager) -> None:
        calls.append(self)
        real_dispose_all(self)

    monkeypatch.setattr(DatabaseManager, "dispose_all", recording_dispose_all)
    # extension_app builds the app of the extension whose folder holds the
    # requesting module: here, a module of the email extension.
    module = Path(__file__).resolve().parents[1] / "extensions/email/probe_test.py"
    request = cast(
        pytest.FixtureRequest, SimpleNamespace(node=SimpleNamespace(path=module))
    )
    lifetime = extension_app_lifetime(request)
    app = next(lifetime)
    assert calls == []
    with pytest.raises(StopIteration):
        next(lifetime)
    assert calls == [app.state.model_registry.database_manager]


# Filled by the first test below and read by the second, which runs after
# the first one's isolated_extension_server has been torn down.
_isolated_files: List[str] = []


def test_each_isolated_extension_server_gets_its_own_database(
    isolated_extension_server: Any,
) -> None:
    """Two servers of the same extension in one test, and one in each test,
    never share a database file, so nothing one leaves reaches the other."""
    import os

    paths = [
        isolated_extension_server(
            "email"
        ).app.state.model_registry.database_manager._database_file_path
        for _ in range(2)
    ]
    assert paths[0] != paths[1]
    assert all(path and os.path.exists(path) for path in paths)
    assert not set(paths) & set(_isolated_files)
    _isolated_files.extend(paths)


def test_isolated_extension_server_databases_are_deleted() -> None:
    import os

    assert len(_isolated_files) == 2, "runs after the test above, in order"
    for path in _isolated_files:
        for suffix in ("", "-wal", "-shm", "-journal"):
            assert not os.path.exists(f"{path}{suffix}"), f"{path}{suffix} kept"


def _bound_registry(disposed: List[str], name: str) -> Any:
    """A registry bound to an app, as instance() leaves one, over a database
    manager that records its disposal."""
    from types import SimpleNamespace

    from zephyrex.pydantic2.registry import ModelRegistry

    registry = ModelRegistry.__new__(ModelRegistry)
    registry.database_manager = SimpleNamespace(
        cleanup_thread=lambda: None,
        dispose_all=lambda: disposed.append(name),
    )
    registry.bind_app(SimpleNamespace(state=SimpleNamespace()))
    return registry


def test_a_disposed_app_is_no_longer_the_attached_registry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The last app built on a worker stayed ModelRegistry.attached() after
    dispose_test_app: request-less APIs (AbstractStaticExtension.root and
    the like) in every later module resolved to it, reopened its database
    (the stray test.email_providers connection during
    AbstractExtensionProvider_test, sf-providers-13a/14a and sf-tests-19)
    and kept the disposed app alive."""
    from zephyrex.pydantic2.registry import ModelRegistry
    from zephyrex.testing.fixtures import dispose_test_app

    monkeypatch.setattr(ModelRegistry, "_attached", None)
    disposed: List[str] = []
    older = _bound_registry(disposed, "older")
    newer = _bound_registry(disposed, "newer")
    older_app, newer_app = older.app, newer.app
    assert ModelRegistry.attached() is newer

    dispose_test_app(older_app)  # not the attached one: newer stays
    assert ModelRegistry.attached() is newer

    dispose_test_app(newer_app)
    assert ModelRegistry.attached() is None
    assert disposed == ["older", "newer"]


def test_a_disposed_app_is_freed(tmp_path: Any) -> None:
    """sf-tests-23b: every app booted and disposed stayed alive, with all it
    built (about 20-30 MB each: routes, schemas, mappers), so a worker that
    boots many apps (Extension_boot_test: 3.85 GB) only grows. Disposing an
    app lets it be collected."""
    import gc
    import weakref

    from zephyrex.testing.apps import boot
    from zephyrex.testing.fixtures import dispose_test_app

    app = boot("meta_logging", tmp_path, "freed")
    registry = app.state.model_registry
    refs = {
        "app": weakref.ref(app),
        "registry": weakref.ref(registry),
        "database_manager": weakref.ref(registry.database_manager),
    }
    dispose_test_app(app)
    del app, registry
    gc.collect()
    alive = [name for name, ref in refs.items() if ref() is not None]
    assert alive == [], f"still alive after dispose: {alive}"


def test_a_disposed_apps_graphql_manager_leaves_the_contribution_registry(
    tmp_path: Any,
) -> None:
    """sf-tests-24b: the process-wide GraphQL contribution registry kept each
    disposed app's GraphQLManager subscribed for rebuilds, and through it the
    app; sf-tests-24d: so did its generated types module in sys.modules.
    Disposing the app unsubscribes it and drops the module."""
    from zephyrex.pydantic2.strawberry.contributions import (
        gql_contribution_registry,
    )
    from zephyrex.testing.apps import boot
    from zephyrex.testing.fixtures import dispose_test_app

    import sys

    app = boot("meta_logging", tmp_path, "gql")
    manager = app.state.model_registry.graphql_manager
    subscribers = gql_contribution_registry()._rebuild_subscribers
    types_module = manager._types_module.__name__
    assert manager._on_contributions_changed in subscribers
    assert types_module in sys.modules
    dispose_test_app(app)
    assert manager._on_contributions_changed not in subscribers
    # sf-tests-24d: its generated types module held every type it built.
    assert types_module not in sys.modules
    # unbind_app can run twice on some paths: a second close is a no-op.
    others = list(subscribers)
    app.state.model_registry.unbind_app()
    manager.close()
    assert subscribers == others


def test_fastapis_dependency_caches_are_still_where_release_looks() -> None:
    """release_app_caches clears FastAPI's private dependency caches by name
    (0.142.2 and 0.165.2 both have them in fastapi.dependencies.models). If an
    upgrade renames them, disposed apps leak again: fail here, by name."""
    from fastapi.dependencies import models

    from zephyrex.app import _FASTAPI_CALLABLE_CACHES

    missing = [
        name
        for name in _FASTAPI_CALLABLE_CACHES
        if not callable(getattr(getattr(models, name, None), "cache_clear", None))
    ]
    assert missing == [], f"fastapi.dependencies.models no longer has {missing}"


def test_an_apps_lifespan_exit_releases_fastapis_caches(tmp_path: Any) -> None:
    """Production retires an app at its lifespan's end (a worker shutting
    down, or a host that embeds the app and goes on): FastAPI's dependency
    caches, filled when the app's routes were built, hold its callables, and
    through them the app, until they are cleared there."""
    from fastapi.dependencies import models
    from fastapi.testclient import TestClient

    from zephyrex.app import _FASTAPI_CALLABLE_CACHES
    from zephyrex.testing.apps import boot
    from zephyrex.testing.fixtures import dispose_test_app

    app = boot("meta_logging", tmp_path, "lifespan")
    try:
        with TestClient(app):
            filled = {
                name: getattr(models, name).cache_info().currsize
                for name in _FASTAPI_CALLABLE_CACHES
            }
        assert any(filled.values()), f"routes filled no cache: {filled}"
        left = {
            name: getattr(models, name).cache_info().currsize
            for name in _FASTAPI_CALLABLE_CACHES
        }
        assert not any(left.values()), f"held after lifespan exit: {left}"
    finally:
        dispose_test_app(app)


@pytest.fixture
def restored_signals() -> Iterator[None]:
    """Put back the SIGTERM and SIGHUP handlers a test replaces."""
    import signal

    sigterm = signal.getsignal(signal.SIGTERM)
    sighup = signal.getsignal(signal.SIGHUP)
    yield
    signal.signal(signal.SIGTERM, sigterm)
    signal.signal(signal.SIGHUP, sighup)


def test_an_apps_signal_handlers_do_not_keep_it_alive(restored_signals: None) -> None:
    """sf-tests-24f: the SIGTERM and SIGHUP handlers closed over their app,
    and the signal table (process-wide, and out of gc's sight) kept every
    app ever built alive."""
    import gc
    import weakref

    from fastapi import FastAPI

    from zephyrex.app import install_sighup_handler

    app = FastAPI()
    install_sighup_handler(app)
    ref = weakref.ref(app)
    del app
    gc.collect()
    assert ref() is None, "the signal handlers keep the app alive"


def test_sigterm_skips_the_handler_of_an_app_that_is_gone(
    restored_signals: None,
) -> None:
    """Each app's SIGTERM handler hands on to the one it replaced; one of an
    app already gone is skipped, so the chain does not grow with every app
    built, and the signal still reaches the handler before them all."""
    import gc
    import os
    import signal
    from types import FrameType
    from typing import Optional

    from fastapi import FastAPI

    from zephyrex.app import install_sighup_handler

    received: List[int] = []

    def earlier(signum: int, frame: Optional[FrameType]) -> None:
        received.append(signum)

    signal.signal(signal.SIGTERM, earlier)
    gone = FastAPI()
    install_sighup_handler(gone)
    del gone
    gc.collect()
    app = FastAPI()
    install_sighup_handler(app)
    handler = signal.getsignal(signal.SIGTERM)
    assert getattr(handler, "_zephyrex_previous") is earlier
    os.kill(os.getpid(), signal.SIGTERM)
    assert received == [signal.SIGTERM]
    assert app.state.draining is True


def test_a_served_app_still_drains_on_sigterm(restored_signals: None) -> None:
    """The handlers hold the app weakly, but a serving app is held by its
    server: after a gc it is still marked draining, and the signal still
    reaches the handler it replaced."""
    import gc
    import os
    import signal
    from types import FrameType, SimpleNamespace
    from typing import Optional

    from fastapi import FastAPI

    from zephyrex.app import install_sighup_handler

    received: List[int] = []

    def earlier(signum: int, frame: Optional[FrameType]) -> None:
        received.append(signum)

    signal.signal(signal.SIGTERM, earlier)
    server = SimpleNamespace(app=FastAPI())  # what uvicorn's server holds
    install_sighup_handler(server.app)
    gc.collect()
    os.kill(os.getpid(), signal.SIGTERM)
    assert server.app.state.draining is True
    assert received == [signal.SIGTERM]


def test_a_closed_graphql_manager_fails_loudly(tmp_path: Any) -> None:
    """typing's caches can keep a generated type, and through its resolvers
    the GraphQLManager, after the app is disposed (sf-tests-24k). The closed
    manager no longer holds the registry, and anything that still calls in
    fails loudly instead of running on a half-torn-down app."""
    from zephyrex.testing.apps import boot
    from zephyrex.testing.fixtures import dispose_test_app

    app = boot("meta_logging", tmp_path, "closed")
    manager = app.state.model_registry.graphql_manager
    dispose_test_app(app)
    with pytest.raises(RuntimeError, match="GraphQLManager is closed"):
        manager.model_registry.get_all_models()
    with pytest.raises(RuntimeError, match="GraphQLManager is closed"):
        manager.create_schema()


def test_no_disposed_app_outlives_the_next_boot(tmp_path: Any) -> None:
    """typing's caches are bounded, so before GraphQLManager.close() let go
    of its registry they kept the last few disposed apps alive (five of
    twelve in sf-tests-24l). Now each disposed app is freed."""
    import gc
    import weakref

    from zephyrex.testing.apps import boot
    from zephyrex.testing.fixtures import dispose_test_app

    apps: List[Any] = []
    for i in range(12):
        app = boot("meta_logging", tmp_path / f"b{i}", f"many{i}")
        apps.append(weakref.ref(app))
        dispose_test_app(app)
        del app
        gc.collect()
        alive = sum(ref() is not None for ref in apps)
        assert alive <= 1, f"{alive} disposed apps alive after boot {i + 1}"


def test_a_disposed_app_leaves_the_test_caches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """zxs-full-86: an extension's cached root rotation, the registry JWT
    helpers mint sessions with, and SQLAlchemy's cache of analysed lambdas
    each kept disposed apps. Another app's rotation stays cached."""
    from types import SimpleNamespace

    from sqlalchemy.sql import lambdas

    from zephyrex.extensions.email.EXT_EMail import EXT_EMail
    from zephyrex.extensions.payment.EXT_Payment import EXT_Payment
    from zephyrex.pydantic2.registry import ModelRegistry
    from zephyrex.testing import fixtures

    monkeypatch.setattr(ModelRegistry, "_attached", None)
    gone = _bound_registry([], "gone")
    other = SimpleNamespace(model_registry=object())
    monkeypatch.setattr(
        EXT_EMail, "_root_rotation_cache", SimpleNamespace(model_registry=gone)
    )
    monkeypatch.setattr(EXT_Payment, "_root_rotation_cache", other)
    monkeypatch.setattr(fixtures, "_TEST_MODEL_REGISTRY", gone)
    lambdas._closure_per_cache_key[("probe",)] = cast(Any, gone)

    fixtures.dispose_test_app(gone.app)

    assert EXT_EMail._root_rotation_cache is None
    assert EXT_Payment._root_rotation_cache is other
    assert fixtures.get_test_model_registry() is None
    assert len(lambdas._closure_per_cache_key) == 0


# Filled by the first test of the class below and read by the second.
_finished: List[Any] = []


class TestAFinishedTestsInstance:
    """zxs-full-86: pytest keeps each test's instance until the session ends,
    and every attribute a test set on it: mostly an app's registry."""

    def test_puts_something_on_itself(self) -> None:
        import weakref

        class Kept:
            pass

        self.kept = Kept()
        _finished.append(weakref.ref(self.kept))

    def test_is_let_go(self) -> None:
        import gc

        assert len(_finished) == 1, "runs after the test above, in order"
        gc.collect()
        assert _finished[0]() is None, "pytest still holds the finished test"


def test_a_later_apps_statements_do_not_keep_a_disposed_app(tmp_path: Any) -> None:
    """zxs-full-83: with no collection between two boots, the disposed app's
    classes were still there when the next app compiled its reads, and its
    statement cache kept them: a worker that boots an app per extension kept
    every one. The test above collects in between, which hid it."""
    import gc
    import weakref

    from sqlalchemy import select

    from zephyrex.logic.BLL_Auth import UserModel
    from zephyrex.testing.apps import boot
    from zephyrex.testing.fixtures import dispose_test_app

    collecting = gc.isenabled()
    gc.disable()
    try:
        app = boot("meta_logging", tmp_path / "first", "first")
        gone = weakref.ref(app.state.model_registry)
        dispose_test_app(app)
        del app
        later = boot("meta_logging", tmp_path / "later", "later")
        try:
            registry = later.state.model_registry
            users = UserModel.DB(registry.DB.manager.Base)
            session = registry.DB.session()
            try:
                session.execute(select(users.id).limit(1)).all()
            finally:
                session.close()
            gc.collect()
            assert gone() is None, "the later app keeps the disposed one"
        finally:
            dispose_test_app(later)
    finally:
        if collecting:
            gc.enable()
