# SPDX-License-Identifier: AGPL-3.0-or-later
"""MHz-normalized efficiency ratchets for framework hot paths.

CPU-bound benchmarks get 15% tolerance (tight — catches subtle regressions).
IO-bound benchmarks (DB creation, migrations, disk) get 50% (absorbs page
cache and disk variance while still catching 2x regressions).
Boot uses subprocess isolation (imports ARE the work).
"""

from __future__ import annotations

import os
from typing import Any, List, Optional

import pytest
from pydantic import Field

from zephyrex.lib.EfficiencyRatchet import (
    ratchet,
    ratchet_scaling,
    ratchet_subprocess,
)

os.environ.setdefault("JWT_SECRET", "test-jwt-secret-32-bytes-or-more-aaaaaa")
os.environ.setdefault("DATABASE_TYPE", "sqlite")
os.environ.setdefault("SEED_DATA", "false")

IO_TOLERANCE = 0.50
CPU_TOLERANCE = 0.15


def _worker_db_prefix(label: str) -> str:
    worker = os.environ.get("PYTEST_XDIST_WORKER", "main")
    return f"bench.{label}.{worker}.{os.getpid()}"


class TestBootPerformance:
    def test_instance_boot(self, tmp_path):
        ratchet_subprocess(
            "boot",
            f"""
import os
os.environ["JWT_SECRET"] = "test-jwt-secret-32-bytes-or-more-aaaaaa"
os.environ["DATABASE_TYPE"] = "sqlite"
os.environ["DATABASE_NAME"] = "bench_boot"
os.environ["DATABASE_PATH"] = "{tmp_path}"
os.environ["SEED_DATA"] = "false"
from zephyrex.app import instance
_mhz_before = _read_mhz()
_t0 = time.process_time()
instance(extensions="", db_prefix="bench.boot")
_elapsed = time.process_time() - _t0
_mhz = (_mhz_before + _read_mhz()) / 2.0
""",
            tolerance=IO_TOLERANCE,
        )


class TestModelRegistryPerformance:
    def test_registry_commit(self, tmp_path, monkeypatch):
        monkeypatch.setenv("DATABASE_NAME", f"bench_registry_{os.getpid()}")
        monkeypatch.setenv("DATABASE_PATH", str(tmp_path))
        from zephyrex.app import create_registry_with_db_manager
        from zephyrex.database.DatabaseManager import DatabaseManager
        from zephyrex.pydantic2.sqlalchemy import prepare_test_registry

        registries: List[Any] = []

        def commit():
            # Built as the app builds one: a bare ModelRegistry binds no
            # models, so its commit had nothing to do. Each on a database of
            # its own, or only the first would create the tables.
            prepare_test_registry()
            prefix = _worker_db_prefix(f"reg{len(registries)}")
            registry = create_registry_with_db_manager(DatabaseManager(prefix), "")
            registries.append(registry)
            registry.commit()

        try:
            ratchet("registry_commit", commit, tolerance=IO_TOLERANCE, repeats=3)
            assert len(registries[0].database_manager.Base.metadata.tables) > 10
        finally:
            for registry in registries:
                registry.unbind_app()
                registry.database_manager.cleanup_thread()
                registry.database_manager.dispose_all()


class TestSQLAlchemyModelCreation:
    @pytest.mark.parametrize("count", [1, 10, 50])
    def test_create_models(self, count):
        from sqlalchemy.orm import DeclarativeBase
        from zephyrex.pydantic2.registry import ModelRegistry
        from zephyrex.pydantic2.sqlalchemy import (
            ApplicationModel,
            create_sqlalchemy_model,
        )

        def create_all():
            base = type("BenchBase", (DeclarativeBase,), {})
            models = []
            for i in range(count):
                model = type(
                    f"BenchModel{i}",
                    (ApplicationModel,),
                    {
                        "__annotations__": {"name": str, "value": Optional[int]},
                        "name": Field(..., description=f"Name {i}"),
                        "value": Field(None),
                    },
                )
                models.append(model)
            registry = ModelRegistry()
            for model in models:
                create_sqlalchemy_model(model, model_registry=registry, base_model=base)

        ratchet(f"create_models_{count}", create_all, tolerance=IO_TOLERANCE)


class TestRouteGenerationPerformance:
    def test_prefix_derivation(self):
        from zephyrex.lib import Naming
        from zephyrex.pydantic2.sqlalchemy import ApplicationModel
        from zephyrex.logic.AbstractLogicManager import AbstractBLLManager

        managers = []
        for i in range(100):
            model = type(
                f"PerfModel{i}", (ApplicationModel,), {"__annotations__": {"name": str}}
            )
            mgr = type(f"PerfManager{i}", (AbstractBLLManager,), {"_model": model})
            managers.append(mgr)

        def derive():
            for mgr in managers:
                Naming.snakecase(mgr.__name__.replace("Manager", ""))

        ratchet(
            "prefix_derivation_100", derive, tolerance=CPU_TOLERANCE, iterations=100
        )


class TestRequestLatency:
    @pytest.fixture(scope="class")
    @classmethod
    def client(cls, request, tmp_path_factory):
        from starlette.testclient import TestClient
        from zephyrex.testing.apps import build_for
        from zephyrex.pydantic2.sqlalchemy import prepare_test_registry

        tmp = tmp_path_factory.mktemp("bench_latency")
        with pytest.MonkeyPatch.context() as env_patch:
            env_patch.setenv("DATABASE_NAME", f"bench_latency_{os.getpid()}")
            env_patch.setenv("DATABASE_PATH", str(tmp))
            env_patch.setenv("SEED_DATA", "true")
            prepare_test_registry()
            app = build_for(request, extensions="", db_prefix=_worker_db_prefix("lat"))
        yield TestClient(app)

    def test_openapi_generation(self, client):
        def generate():
            client.app.openapi_schema = None  # else the first answer is kept
            assert client.app.openapi()["paths"]

        ratchet("openapi_generation", generate, tolerance=IO_TOLERANCE)

    def test_health_check(self, client):
        ratchet(
            "health_check",
            lambda: client.get("/"),
            tolerance=CPU_TOLERANCE,
            iterations=10,
        )


class TestScalingRatchets:
    """Big-O *complexity-exponent* guards (ratchet_scaling), complementing the
    wall-time point ratchets above.

    These fit the empirical exponent k in ``time ~ N**k`` and ratchet it
    downward-only, so a regression of the #230 O(n^2)->O(n) work (ModelRegistry
    bind name-index, dependency-graph inverted index) back toward quadratic —
    which pushes k from ~1 to ~2 — trips the ratchet even though the absolute
    wall-time is small at these sizes. The per-fix deterministic count/scan-based
    tests are the primary guards; this is the timing backstop the operator asked
    for.
    """

    def test_sqlalchemy_model_creation_scaling(self):
        from sqlalchemy.orm import DeclarativeBase

        from zephyrex.pydantic2.registry import ModelRegistry
        from zephyrex.pydantic2.sqlalchemy import (
            ApplicationModel,
            create_sqlalchemy_model,
        )

        def build(n: int) -> None:
            base = type("ScaleBase", (DeclarativeBase,), {})
            registry = ModelRegistry()
            for i in range(n):
                model = type(
                    f"ScaleModel{i}",
                    (ApplicationModel,),
                    {
                        "__annotations__": {"name": str, "value": Optional[int]},
                        "name": Field(..., description=f"n{i}"),
                        "value": Field(None),
                    },
                )
                create_sqlalchemy_model(model, model_registry=registry, base_model=base)

        # margin 0.6: per-model creation has real variance, but a regression to
        # quadratic model registration pushes the exponent ~+1.0, well past this.
        ratchet_scaling(
            "sqlalchemy_model_creation", build, sizes=[40, 80, 160], margin=0.6
        )
