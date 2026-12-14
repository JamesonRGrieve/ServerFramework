# SPDX-License-Identifier: AGPL-3.0-or-later
import os
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from enum import Enum
from typing import Any, Dict, List, Sequence, Set, Type

import pytest
from pydantic import ConfigDict, Field

from zephyrex.AbstractTest import AbstractTest, ClassOfTestsConfig
from conftest import (
    add_user_to_team,
    create_role,
    create_team,
    create_user,
    generate_test_email,
    make_admin_a,
    make_admin_b,
    make_mod_b,
    make_mod_b_role,
    make_team_a,
    make_team_b,
    make_user_b,
)
from zephyrex.extensions.AbstractExtensionProvider import AbstractStaticExtension
from zephyrex.lib.Dependencies import Dependencies
from zephyrex.lib.Environment import env
from zephyrex.lib.Logging import logger


class ExtensionTestType(str, Enum):
    STRUCTURE = "structure"
    METADATA = "metadata"
    DEPENDENCIES = "dependencies"
    ABILITIES = "abilities"
    ENVIRONMENT = "environment"
    ROTATION = "rotation"
    PERFORMANCE = "performance"
    CONCURRENCY = "concurrency"
    MODEL_REGISTRY = "model_registry"
    DATABASE_ISOLATION = "database_isolation"


class ExtensionTestConfig(ClassOfTestsConfig):
    """Configuration for extension testing behavior."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    test_types: Set[ExtensionTestType] = Field(
        default_factory=lambda: set(ExtensionTestType)
    )
    expected_abilities: Set[str] = Field(default_factory=set)
    expected_dependencies: Dependencies = Field(
        default_factory=lambda: Dependencies([])
    )
    expected_env_vars: Dict[str, Any] = Field(default_factory=dict)
    performance_thresholds: Dict[str, float] = Field(
        default_factory=lambda: {
            "cache_improvement_min": 2.0,
            "concurrent_threads": 10,
            "performance_iterations": 100,
        }
    )
    skip_rotation_tests: bool = False
    skip_performance_tests: bool = False


def server_extensions(
    extension_class: Type[AbstractStaticExtension],
    with_optional: Sequence[str] = (),
) -> List[str]:
    """The extensions a test server for ``extension_class`` boots: it, the
    extensions it requires (a parent row's routes must exist to create one),
    any optional dependency named in ``with_optional``, then the core
    companions (invitation, permission and metadata flows). An optional
    dependency is otherwise left out: it can pull in a whole tree (the ai
    extension under conversations) that the tests never touch."""
    from conftest import CORE_COMPANION_EXTENSIONS

    names = [extension_class.name.lower()]
    for dep in extension_class.dependencies.ext:
        if dep.optional and dep.name not in with_optional:
            continue
        if dep.name not in names:
            names.append(dep.name)
    for name in with_optional:
        if name not in names:
            names.append(name)
    return names + [c for c in CORE_COMPANION_EXTENSIONS if c not in names]


# A module's test servers by (extensions, database prefix): the fixture is
# module-scoped, but defined on the class, so pytest builds one per class.
_MODULE_SERVERS = "_zephyrex_extension_servers"


def server_db_prefix(extension_name: str, optional: Sequence[str] = ()) -> str:
    """The test database an extension server uses: one per extension and
    xdist worker, and one more per set of optional extensions booted with
    it. A file is never shared by two extension lists: a migration that
    found its table missing in one (ai_prompts' messages.prompt_id, without
    conversations) is recorded as applied and never runs for the other."""
    prefix = f"test.{extension_name}"
    if optional:
        prefix += "+" + "+".join(sorted(optional))
    worker_id = os.environ.get("PYTEST_XDIST_WORKER", "")
    return f"{prefix}.{worker_id}" if worker_id else prefix


class ExtensionServerMixin:
    """Simplified mixin for extension server fixtures."""

    extension_class: Type[AbstractStaticExtension] | None = None
    # Optional dependency extensions this class's tests need booted too.
    with_optional_extensions: Sequence[str] = ()

    @pytest.fixture(scope="module")
    def server(self, request):
        """An isolated test server for the extension, disposed when the
        module's tests are done. Every class of a module that boots the same
        extensions shares one: they already share its database file, and
        each kept its own app (routes, schema, mappers) alive until the
        module ended."""
        if not self.extension_class:
            pytest.skip("extension_class not defined, test cannot run")

        from zephyrex.pydantic2.sqlalchemy import prepare_test_registry

        from fastapi.testclient import TestClient

        test_db_prefix = server_db_prefix(
            self.extension_class.name.lower(), self.with_optional_extensions
        )
        extension_list = ",".join(
            server_extensions(self.extension_class, self.with_optional_extensions)
        )
        shared: Dict[tuple, Any] = request.module.__dict__.setdefault(
            _MODULE_SERVERS, {}
        )
        key = (extension_list, test_db_prefix)
        if key in shared:
            return shared[key]

        prepare_test_registry()
        # No try/except: a server that fails to build is a failing suite, not
        # a skipped one (this used to hide whole extensions' test modules).
        from zephyrex.testing.apps import build_for

        app = build_for(request, db_prefix=test_db_prefix, extensions=extension_list)
        client = TestClient(app)
        shared[key] = client
        # The first class's fixture disposes the app at module teardown, when
        # every class sharing it is done.
        request.addfinalizer(lambda: shared.pop(key, None))
        return client

    @pytest.fixture(scope="module")
    def admin_a(self, server):
        """Admin user for team_a"""
        return make_admin_a(server)

    @pytest.fixture(scope="module")
    def team_a(self, server, admin_a):
        """Create team_a for testing"""
        return make_team_a(server, admin_a)

    @pytest.fixture(scope="module")
    def admin_b(self, server):
        """Admin user for team_b"""
        return make_admin_b(server)

    @pytest.fixture(scope="module")
    def team_b(self, server, admin_b):
        """Create team_b for testing"""
        return make_team_b(server, admin_b)

    @pytest.fixture(scope="module")
    def user_b(self, server, team_b):
        """Regular user for team_b"""
        return make_user_b(server, team_b)

    @pytest.fixture(scope="module")
    def mod_b_role(self, server, admin_a, team_b):
        """Moderator role for team_b"""
        return make_mod_b_role(server, admin_a, team_b)

    @pytest.fixture(scope="module")
    def mod_b(self, server, admin_b, team_b, mod_b_role):
        """Moderator user for team_b"""
        return make_mod_b(server, admin_b, team_b, mod_b_role)

    @pytest.fixture(scope="module")
    def model_registry(self, server):
        """Get the isolated model registry from the extension server."""
        if not hasattr(server.app.state, "model_registry"):
            pytest.skip("No isolated model registry found on extension server")
        return server.app.state.model_registry

    @pytest.fixture(scope="module")
    def extension_db(self, server):
        """Get a database session for testing from the extension server."""
        session = server.app.state.model_registry.database_manager.get_session()
        try:
            yield session
        finally:
            session.close()


class AbstractEXTTest(AbstractTest, ExtensionServerMixin):
    """
    Configuration-driven abstract base class for testing static extension components.

    Provides a flexible framework for testing extensions with configurable test types,
    expectations, and behavior. Tests are driven by ExtensionTestConfig rather than
    hard-coded test methods.
    """

    extension_class: Type[AbstractStaticExtension] | None = None
    test_config: ExtensionTestConfig = ExtensionTestConfig()

    @classmethod
    def setup_class(cls):
        """Override setup_class to avoid accessing non-existent attributes."""
        logger.debug(f"Setting up extension test class: {cls.__name__}")
        # ExtensionTestConfig doesn't have timeout or gh_action_skip attributes
        # so we skip the AbstractTest setup_class implementation

    def teardown_method(self, method):
        """Override teardown_method to avoid accessing non-existent attributes."""
        logger.debug(f"Tearing down test method: {method.__name__}")
        # ExtensionTestConfig doesn't have cleanup attribute
        # so we skip the AbstractTest teardown_method implementation

    @pytest.fixture
    def extension(self) -> Type[AbstractStaticExtension]:
        """Get the extension class for testing."""
        if not self.extension_class:
            pytest.skip("extension_class not defined, test cannot run")
        return self.extension_class

    def test_install_pip_dependencies(self):
        """Install PIP dependencies required by the extension."""
        from zephyrex.lib.Dependencies import (
            check_pip_dependencies,
            install_pip_dependencies,
        )

        pip_deps = self.extension_class.pip_dependencies
        install_pip_dependencies(pip_deps, only_missing=True)
        final_status = check_pip_dependencies(pip_deps)
        for dep_name, satisfied in final_status.items():
            assert satisfied, f"PIP dependency {dep_name} not satisfied after install"

    def test_query_lint(self) -> None:
        """The extension's modules read no whole table, filter no listed rows
        in Python by an attribute, and list nothing once per loop item
        (``zephyrex.testing.QueryLint``; rpg-ai, 2026-12-10). A finding that
        is fine says why on its line: ``# query-lint: <reason>``.

        The framework's own extensions are held by a shrinking baseline
        instead (``QueryLint_test``)."""
        import inspect
        from pathlib import Path

        from zephyrex.testing.QueryLint import lint_paths, source_files

        assert self.extension_class is not None, "extension_class is not set"
        if self.extension_class.__module__.startswith("zephyrex."):
            return
        source = inspect.getsourcefile(self.extension_class)
        assert source is not None, f"no source for {self.extension_class!r}"
        root = Path(source).parent
        files = list(source_files(root))
        assert files, f"query lint read no modules under {root}"
        found = lint_paths(files, root.parent)
        assert not found, "Query lint:\n" + "\n".join(str(f) for f in found)

    def _should_run_test(self, test_type: ExtensionTestType) -> bool:
        """Check if a test type should be run based on configuration."""
        return test_type in self.test_config.test_types

    def _skip_if_not_configured(self, test_type: ExtensionTestType):
        """Skip test if not configured to run."""
        if not self._should_run_test(test_type):
            pytest.skip(f"Test type {test_type.value} not configured to run")

    @pytest.mark.parametrize(
        "test_type",
        sorted(
            [
                ExtensionTestType.STRUCTURE,
                ExtensionTestType.METADATA,
                ExtensionTestType.DEPENDENCIES,
                ExtensionTestType.ABILITIES,
                ExtensionTestType.ENVIRONMENT,
            ]
        ),
    )
    def test_extension_basic_functionality(
        self, extension, test_type: ExtensionTestType
    ):
        """Parameterized test for basic extension functionality."""
        self._skip_if_not_configured(test_type)

        if test_type == ExtensionTestType.STRUCTURE:
            self._test_structure(extension)
        elif test_type == ExtensionTestType.METADATA:
            self._test_metadata(extension)
        elif test_type == ExtensionTestType.DEPENDENCIES:
            self._test_dependencies(extension)
        elif test_type == ExtensionTestType.ABILITIES:
            self._test_abilities(extension)
        elif test_type == ExtensionTestType.ENVIRONMENT:
            self._test_environment(extension)

    def _test_structure(self, extension):
        """Test extension structure."""
        import inspect

        assert inspect.isclass(extension), "Extension must be a class"

        required_attrs = [
            "name",
            "version",
            "description",
            "dependencies",
            "_env",
            "root",
        ]
        for attr in required_attrs:
            assert hasattr(extension, attr), f"Extension must have {attr} attribute"

        required_properties = ["abilities"]
        for prop in required_properties:
            assert hasattr(extension, prop), f"Extension must have {prop} property"

    def _test_metadata(self, extension):
        """Test extension metadata."""
        assert isinstance(extension.name, str), "Extension name must be string"
        assert isinstance(extension.version, str), "Extension version must be string"
        assert isinstance(
            extension.description, str
        ), "Extension description must be string"

        version_parts = extension.version.split(".")
        assert (
            len(version_parts) >= 2
        ), "Version should have at least major.minor format"

    def _test_dependencies(self, extension):
        """Test extension dependencies."""
        assert isinstance(
            extension.dependencies, Dependencies
        ), "Dependencies must be Dependencies instance"

        for attr in ["sys", "pip", "ext", "install", "check", "get_missing", "summary"]:
            assert hasattr(
                extension.dependencies, attr
            ), f"Dependencies must have {attr}"

    def _test_abilities(self, extension):
        """Test extension abilities."""
        abilities = extension.abilities
        assert isinstance(abilities, set), "Abilities must be a set"

        if self.test_config.expected_abilities:
            for expected_ability in self.test_config.expected_abilities:
                assert (
                    expected_ability in abilities
                ), f"Expected ability {expected_ability} not found"

    def _test_environment(self, extension):
        """Test extension environment variables."""
        env_vars = extension._env
        assert isinstance(env_vars, dict), "_env property must return a dictionary"

    def test_model_registry_functionality(self, model_registry):
        """Test model registry functionality."""
        self._skip_if_not_configured(ExtensionTestType.MODEL_REGISTRY)

        from zephyrex.pydantic2.registry import ModelRegistry

        assert isinstance(
            model_registry, ModelRegistry
        ), "Should have ModelRegistry instance"

        bound_models = model_registry.get_bound_models()
        assert len(bound_models) > 0, "Registry should have bound models"
        assert model_registry.is_committed(), "Registry should be committed"

    def _root_rotation(self, server, *, cold: bool = False):
        """This extension's root RotationManager, resolved against this suite's
        own app (another fixture may have built and attached a different one).

        Only an extension that ships no providers legitimately has no root
        rotation; for any other, ``None`` is a defect, not a skip.
        """
        extension = self.extension_class
        assert extension is not None, "extension_class not defined"
        if not extension.providers:
            pytest.skip(f"{extension.name} ships no providers")
        server.app.state.model_registry.bind_app(server.app)
        if cold:
            extension._root_rotation_cache = None
        root_rotation = extension.root
        assert (
            root_rotation is not None
        ), f"{extension.__name__}.root did not resolve its root rotation"
        return root_rotation

    def test_rotation_system(self, server):
        """Test rotation system functionality."""
        self._skip_if_not_configured(ExtensionTestType.ROTATION)

        if self.test_config.skip_rotation_tests:
            pytest.skip("Rotation tests disabled in configuration")

        if not self.extension_class:
            pytest.skip("extension_class not defined")

        root_rotation = self._root_rotation(server)
        assert root_rotation.target_id, "root must target the extension's rotation"
        assert hasattr(
            root_rotation, "rotate"
        ), "Rotation manager must have rotate method"
        assert callable(root_rotation.rotate), "rotate must be callable"

    def test_performance_metrics(self, server):
        """Test performance metrics."""
        self._skip_if_not_configured(ExtensionTestType.PERFORMANCE)

        if self.test_config.skip_performance_tests:
            pytest.skip("Performance tests disabled in configuration")

        if not self.extension_class:
            pytest.skip("extension_class not defined")

        # Measure clean lookup
        start_time = time.time()
        root_rotation_1 = self._root_rotation(server, cold=True)
        clean_lookup_time = time.time() - start_time

        # Measure cached lookup
        start_time = time.time()
        root_rotation_2 = self.extension_class.root
        cached_lookup_time = time.time() - start_time

        assert root_rotation_1 is root_rotation_2, "Root rotation should be cached"
        assert cached_lookup_time < clean_lookup_time, "Cached lookup should be faster"

        min_improvement = self.test_config.performance_thresholds[
            "cache_improvement_min"
        ]
        cache_improvement = clean_lookup_time / cached_lookup_time
        assert (
            cache_improvement > min_improvement
        ), f"Cache should provide >{min_improvement}x improvement"

    def test_concurrent_access(self, server):
        """Test concurrent access to extension."""
        self._skip_if_not_configured(ExtensionTestType.CONCURRENCY)

        if not self.extension_class:
            pytest.skip("extension_class not defined")

        self._root_rotation(server)

        def access_root_property():
            return self.extension_class.root

        num_threads = self.test_config.performance_thresholds["concurrent_threads"]
        results = []

        with ThreadPoolExecutor(max_workers=num_threads) as executor:
            futures = [
                executor.submit(access_root_property) for _ in range(num_threads)
            ]

            for future in as_completed(futures):
                try:
                    result = future.result(timeout=5)
                    results.append(result)
                except Exception as e:
                    pytest.fail(f"Concurrent access failed: {str(e)}")

        assert len(results) == num_threads, "Should have results from all threads"
        first_result = results[0]
        for result in results[1:]:
            assert (
                result is first_result
            ), "All threads should get the same cached instance"

    def test_cache_effectiveness(self, server):
        """Test cache effectiveness over multiple iterations."""
        self._skip_if_not_configured(ExtensionTestType.PERFORMANCE)

        if self.test_config.skip_performance_tests:
            pytest.skip("Performance tests disabled in configuration")

        if not self.extension_class:
            pytest.skip("extension_class not defined")

        num_accesses = self.test_config.performance_thresholds["performance_iterations"]
        start_time = time.time()
        self._root_rotation(server, cold=True)
        access_times = [time.time() - start_time]

        for _ in range(num_accesses - 1):
            start_time = time.time()
            self.extension_class.root
            access_times.append(time.time() - start_time)

        first_access_time = access_times[0]
        avg_cached_time = sum(access_times[1:]) / (num_accesses - 1)

        min_improvement = self.test_config.performance_thresholds[
            "cache_improvement_min"
        ]
        cache_improvement = first_access_time / avg_cached_time
        assert (
            cache_improvement > min_improvement
        ), f"Cache should provide >{min_improvement}x improvement"

    def test_database_isolation(self, server):
        """Test database isolation."""
        self._skip_if_not_configured(ExtensionTestType.DATABASE_ISOLATION)

        if not self.extension_class:
            pytest.skip("extension_class not defined")

        expected_db_prefix = server_db_prefix(
            self.extension_class.name.lower(), self.with_optional_extensions
        )

        db_manager = server.app.state.model_registry.database_manager

        assert hasattr(
            db_manager, "db_prefix"
        ), "Database manager should have db_prefix"
        assert (
            db_manager.db_prefix == expected_db_prefix
        ), f"Database prefix should be {expected_db_prefix}"

    def test_hook_and_ability_system(self):
        """Test hook and ability decorator system."""
        if not self.extension_class:
            pytest.skip("extension_class not defined")

        # Test that extension has abilities (the actual abilities set)
        assert hasattr(
            self.extension_class, "abilities"
        ), "Extension must have abilities property"
        assert hasattr(
            self.extension_class, "_abilities"
        ), "Extension must have _abilities attribute"

        abilities = self.extension_class.abilities
        assert isinstance(abilities, set), "abilities should be a set"

        # Test get_abilities method if it exists
        if hasattr(self.extension_class, "get_abilities"):
            get_abilities_result = self.extension_class.get_abilities()
            assert isinstance(
                get_abilities_result, set
            ), "get_abilities should return a set"
            assert (
                get_abilities_result == abilities
            ), "get_abilities should match abilities property"

    def test_dependency_operations(self):
        """Test dependency operations."""
        if not self.extension_class:
            pytest.skip("extension_class not defined")

        dependencies = self.extension_class.dependencies
        loaded_extensions = {"core": "1.0.0"}

        # Test operations don't raise exceptions
        try:
            dependencies.check(loaded_extensions)
            dependencies.get_missing(loaded_extensions)
            dependencies.summary()
        except Exception as e:
            pytest.fail(f"Dependency operations should not raise exceptions: {e}")

        # Test extension dependencies if they exist
        if dependencies.ext:
            env_csv = dependencies.ext.env
            assert isinstance(env_csv, str), "Environment CSV should be a string"

    def test_provider_discovery(self):
        """Test provider discovery functionality."""
        if not self.extension_class:
            pytest.skip("extension_class not defined")

        providers = self.extension_class.providers
        assert isinstance(providers, list), "Providers should be a list"
        # Providers list may be empty in test environment, which is acceptable

    def test_get_rotation_provider_instances_seed_data(self, server):
        """Every seed row links this extension's root rotation to a provider
        instance."""
        if not self.extension_class:
            pytest.skip("extension_class not defined")

        server.app.state.model_registry.bind_app(server.app)
        seed_data = self.extension_class.get_rotation_provider_instances_seed_data()
        assert isinstance(seed_data, list), "Seed data should be a list"
        if seed_data:
            root = self._root_rotation(server)
        for item in seed_data:
            assert set(item) == {"rotation_id", "provider_instance_id", "parent_id"}
            assert item["rotation_id"] == root.target_id
            assert item["provider_instance_id"]
            assert item["parent_id"] is None

    # Factory method for creating test configurations
    @classmethod
    def create_config(
        cls,
        test_types: Set[ExtensionTestType] | None = None,
        expected_abilities: Set[str] | None = None,
        skip_rotation: bool = False,
        skip_performance: bool = False,
        **kwargs,
    ) -> ExtensionTestConfig:
        """Factory method for creating test configurations."""
        return ExtensionTestConfig(
            test_types=test_types or set(ExtensionTestType),
            expected_abilities=expected_abilities or set(),
            skip_rotation_tests=skip_rotation,
            skip_performance_tests=skip_performance,
            **kwargs,
        )

    # Convenience methods for common test configurations
    @classmethod
    def basic_config(cls) -> ExtensionTestConfig:
        """Basic test configuration for minimal testing."""
        return cls.create_config(
            test_types={
                ExtensionTestType.STRUCTURE,
                ExtensionTestType.METADATA,
                ExtensionTestType.DEPENDENCIES,
            },
            skip_rotation=True,
            skip_performance=True,
        )

    @classmethod
    def full_config(
        cls, expected_abilities: Set[str] | None = None
    ) -> ExtensionTestConfig:
        """Full test configuration for comprehensive testing."""
        return cls.create_config(
            test_types=set(ExtensionTestType),
            expected_abilities=expected_abilities,
        )

    @classmethod
    def performance_config(cls) -> ExtensionTestConfig:
        """Performance-focused test configuration."""
        return cls.create_config(
            test_types={
                ExtensionTestType.STRUCTURE,
                ExtensionTestType.PERFORMANCE,
                ExtensionTestType.CONCURRENCY,
            },
        )
