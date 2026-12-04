# SPDX-License-Identifier: AGPL-3.0-or-later
"""Every app a shared fixture builds is disposed when it goes out of scope,
and every app builder gives each xdist worker its own database."""

from typing import Any, Iterator, List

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
