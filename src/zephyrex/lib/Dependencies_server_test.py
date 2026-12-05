# SPDX-License-Identifier: AGPL-3.0-or-later
"""The extension test server a dependency set opens is disposed on exit."""

import os
import sys
import uuid
from typing import Any

import pytest

from zephyrex.lib.Dependencies import _ExtServerContext
from zephyrex.testing import leaks


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="reads /proc")
def test_the_server_closes_its_database_on_exit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import zephyrex.app

    real_instance = zephyrex.app.instance
    prefix = f"test.extctx.{leaks.worker()}.{uuid.uuid4().hex[:8]}"

    def own_database(**kwargs: Any) -> Any:
        return real_instance(db_prefix=prefix, **kwargs)

    monkeypatch.setattr(zephyrex.app, "instance", own_database)
    before = leaks.open_sqlite_files() or {}
    with _ExtServerContext("") as client:
        path = client.app.state.model_registry.database_manager._database_file_path
        assert path in leaks.left_open(before, leaks.open_sqlite_files() or {}, ())
    assert leaks.module_leaks(before) == {}
    for suffix in ("", "-wal", "-shm", "-journal"):
        if os.path.exists(f"{path}{suffix}"):
            os.remove(f"{path}{suffix}")
