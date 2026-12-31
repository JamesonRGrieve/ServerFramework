# SPDX-License-Identifier: AGPL-3.0-or-later
"""Shared pytest fixtures for zephyrex and its consumer projects.

Register from a conftest with::

    pytest_plugins = ["zephyrex.testing.fixtures"]

so the framework and every downstream app boot their test server, database
session, and admin/team fixtures from one place (DRY). The framework-only
external-API sandbox fixture and the pytest hooks stay in the framework's
own conftest.
"""

import os
import sys
import uuid
from typing import Dict, List

# bcrypt's lowest cost, for the hashes a test suite makes. Read once, when
# BLL_Auth is imported, so it is set before the imports below; a consumer
# whose conftest imports BLL_Auth before loading this plugin sets it there.
TEST_BCRYPT_ROUNDS = "4"


def default_test_environment() -> None:
    """Environment defaults for a test run, kept wherever already set.

    The production bcrypt cost spends about a quarter of a second on every
    hash and every check, and a suite makes and signs in many users.
    """
    os.environ.setdefault("BCRYPT_ROUNDS", TEST_BCRYPT_ROUNDS)


default_test_environment()

import pytest  # noqa: E402
from zephyrex.testing.fake import lazy_faker
from fastapi.testclient import TestClient

from zephyrex.bootstrap import setup_python_path
from zephyrex.lib.Environment import env, refresh_settings
from zephyrex.lib.Logging import logger
from zephyrex.pydantic2.sqlalchemy import prepare_test_registry
from zephyrex.testing.factories import (
    add_user_to_team,
    authorize_user,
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

CORE_COMPANION_EXTENSIONS = (
    "metadata",
    "auth_lockout",
    "auth_recovery_questions",
    "auth_invitations",
    "auth_session",
    "acl_rbac",
)

_CORE_TEST_EXTENSIONS = ",".join(CORE_COMPANION_EXTENSIONS)


# =============================================================================
# CENTRALIZED TEST DATA GENERATORS (from PR #104)
# =============================================================================

faker = lazy_faker()


class FieldGenerators:
    """Reusable field generators for test data — eliminates per-test Faker boilerplate.

    Usage::

        class TestMyEntity(AbstractBLLTest):
            create_fields = {
                "email": FieldGenerators.email(),
                "name": FieldGenerators.unique_name("Entity"),
            }
    """

    @staticmethod
    def email(prefix: str = "test"):
        return lambda: f"{prefix}_{faker.word()}_{faker.random_int()}@example.com"

    @staticmethod
    def unique_name(entity_type: str = "Test"):
        return lambda: f"{entity_type} {faker.word()} {faker.random_int()}"

    @staticmethod
    def username(prefix: str = "user"):
        return lambda: f"{prefix}_{faker.word()}_{faker.random_int()}"

    @staticmethod
    def uuid_string():
        return lambda: str(uuid.uuid4())

    @staticmethod
    def sentence():
        return lambda: faker.sentence()

    @staticmethod
    def word():
        return lambda: faker.word()

    @staticmethod
    def company():
        return lambda: faker.company()

    @staticmethod
    def first_name():
        return lambda: faker.first_name()

    @staticmethod
    def last_name():
        return lambda: faker.last_name()


# Registry for JWT helpers that mint sessions outside the login flow.
# Populated by the `server` / `mock_server` fixtures below. M-1 made
# `jti` mandatory on every JWT and gated on a live SessionModel row, so
# test helpers that emit ad-hoc tokens need a registry to mint the row.
_TEST_MODEL_REGISTRY = None


def _set_test_model_registry(registry) -> None:
    global _TEST_MODEL_REGISTRY
    _TEST_MODEL_REGISTRY = registry


def get_test_model_registry():
    return _TEST_MODEL_REGISTRY


@pytest.fixture(autouse=True)
def _restore_settings_after_test():
    """Restore critical env vars and the settings singleton after each test.

    Tests that use ``patch.dict(os.environ, ..., clear=True)`` wipe all env
    vars for the duration of the ``with`` block.  If any code path within
    that block materialises a new ``AppSettings`` (directly or via
    ``refresh_settings``), the singleton picks up an auto-generated
    JWT_SECRET that persists after the env is restored — breaking JWT
    verification for later tests on the same xdist worker.

    Force-reset the env vars before refreshing settings to ensure the
    values are correct regardless of monkeypatch/patch.dict restoration
    order.

    Every other variable gets back the value it had when the test started.
    A test that sets one directly (or runs code that does: ``run()``, the
    CLI, a migration adding an extension) and does not undo it would
    otherwise reach every later test on the worker: an ``APP_EXTENSIONS``
    naming an extension no root holds fails each boot after it.
    """
    before = dict(os.environ)
    yield
    restore_environment(before)
    os.environ["JWT_SECRET"] = "test-jwt-secret-32-bytes-or-more-aaaaaa"
    os.environ["JWT_AUDIENCE"] = "test-aud"
    os.environ["JWT_ISSUER"] = "test-iss"
    from zephyrex.lib.Environment import refresh_settings

    refresh_settings()


def restore_environment(before: Dict[str, str]) -> List[str]:
    """Put ``os.environ`` back to ``before``: drop the variables added since,
    reset the ones changed or removed. Returns the names it put back."""
    changed = []
    for key in [key for key in os.environ if key not in before]:
        del os.environ[key]
        changed.append(key)
    for key, value in before.items():
        if os.environ.get(key) != value:
            os.environ[key] = value
            changed.append(key)
    return sorted(changed)


def dispose_test_app(app) -> None:
    """Close a test app's sessions and dispose its database engines.

    A fixture that builds an app calls this when the app goes out of scope;
    otherwise its engines, pooled connections and open SQLite files stay
    with the worker until it exits.
    """
    registry = app.state.model_registry
    # First: a disposed app left attached is what request-less APIs
    # (ModelRegistry.attached()) resolve to in every later test on the
    # worker, reopening its database and keeping it alive.
    registry.unbind_app()
    db_manager = registry.database_manager
    db_manager.cleanup_thread()
    db_manager.dispose_all()
    # Every read hides soft-deleted rows with a loader criteria on
    # SoftDeleteMixin, and SQLAlchemy compiles that against each mapped
    # subclass in the process: the statement cache of the next app kept this
    # one's mappers, and all they reach, unless a collection came first
    # (a worker passed 10 GB, zxs-full-83). A disposed class is not mapped.
    base = getattr(db_manager, "_base", None)
    if base is not None:
        base.registry.dispose()
    from zephyrex.app import release_app_caches

    release_app_caches()
    _release_test_caches(registry)


def _release_test_caches(registry) -> None:
    """Drop what else in the process holds a disposed app's registry
    (zxs-full-86 found each of these keeping finished apps)."""
    from sqlalchemy.sql import lambdas

    from zephyrex.extensions.AbstractExtensionProvider import AbstractStaticExtension

    if get_test_model_registry() is registry:
        _set_test_model_registry(None)
    # An extension class caches the root rotation it last looked up.
    pending = [AbstractStaticExtension]
    while pending:
        extension = pending.pop()
        pending.extend(extension.__subclasses__())
        cached = vars(extension).get("_root_rotation_cache")
        if getattr(cached, "model_registry", None) is registry:
            extension._root_rotation_cache = None
    # SQLAlchemy caches the soft-delete criterion per mapped class. Private
    # API, looked up by name; FixtureTeardown_test fails if it is renamed.
    lambda_cache = getattr(lambdas, "_closure_per_cache_key", None)
    if lambda_cache is not None:
        lambda_cache.clear()


@pytest.hookimpl(wrapper=True)
def pytest_runtest_protocol(item):
    """Let go of a finished test's class instance. pytest keeps it on the
    item until the session ends, and with it whatever the test put on
    ``self``: a server, a session, a model registry. Each kept a finished
    app alive (zxs-full-86). Asked for again, pytest makes a new one."""
    try:
        return (yield)
    finally:
        if isinstance(item.parent, pytest.Class):
            for kept in ("_instance", "_obj"):
                vars(item).pop(kept, None)


def remove_test_database(app) -> None:
    """Delete a disposed test app's SQLite file and its journal files."""
    path = app.state.model_registry.database_manager._database_file_path
    if not path:
        return
    for suffix in ("", "-wal", "-shm", "-journal"):
        try:
            os.remove(f"{path}{suffix}")
        except FileNotFoundError:
            pass


def pytest_addoption(parser):
    from zephyrex.testing import syspath

    parser.addini(
        syspath.INI,
        "Fail a test, module or module import that leaves sys.path changed "
        f"(default true; {syspath.ENV}=0 also turns it off)",
        type="bool",
        default=True,
    )


@pytest.fixture(autouse=True)
def _test_leaves_sys_path_alone(request):
    """Fail the test that leaves ``sys.path`` changed (see
    zephyrex.testing.syspath): the package directory left on it makes the
    framework's subpackages top-level for every later test on the worker.
    The first test of a module whose import changed it fails for that."""
    from zephyrex.testing import syspath

    if not syspath.enabled(request.config):
        yield
        return
    module = request.node.getparent(pytest.Module)
    changed = getattr(module, syspath.IMPORT_CHANGE, None)
    if changed:
        setattr(module, syspath.IMPORT_CHANGE, None)
        pytest.fail(syspath.describe("importing this module", changed), pytrace=False)
    with syspath.kept("this test"):
        yield


REGISTRY_ADDITIONS = "registry_additions"


@pytest.fixture(autouse=True)
def _test_leaves_registries_alone(request):
    """Fail the test that removes or replaces an entry of a declared
    registry (see zephyrex.testing.registries) and leaves it so: the next
    test on the worker, in whatever file, inherits it. Additions are only
    counted (``registry_additions`` on the report). A test the allowlist
    names is let through while it leaks, and fails once it stops."""
    from zephyrex.testing import registries
    from zephyrex.testing.registry_allowlist import ALLOWED

    before = registries.snapshot()
    yield
    leaked, added = registries.leaks(before, registries.snapshot())
    if added:
        request.node.user_properties.append((REGISTRY_ADDITIONS, added))
    allowed = ALLOWED.get(request.node.nodeid)
    if leaked and allowed is None:
        pytest.fail(
            "this test left registries changed (put them back, e.g. "
            "monkeypatch.setitem / setattr):\n  " + "\n  ".join(leaked),
            pytrace=False,
        )
    if allowed is not None and not leaked:
        owner, finding, _ = allowed
        pytest.fail(
            f"no longer leaks: remove it from zephyrex.testing.registry_allowlist "
            f"({owner}, {finding})",
            pytrace=False,
        )


@pytest.fixture(scope="module", autouse=True)
def _module_leaves_sys_path_alone(request):
    """Fail the module whose module- or class-scoped fixtures leave
    ``sys.path`` changed (see zephyrex.testing.syspath)."""
    from zephyrex.testing import syspath

    if not syspath.enabled(request.config):
        yield
        return
    with syspath.kept("this module's fixtures"):
        yield


@pytest.hookimpl(hookwrapper=True)
def pytest_make_collect_report(collector):
    """Note a test module whose import changes ``sys.path`` (ff0eec13's
    import-time append) and put it back; its first test fails for it. Only
    under ``--import-mode=importlib``, the suite's, in which pytest itself
    leaves ``sys.path`` alone."""
    from zephyrex.testing import syspath

    before = list(sys.path)
    yield
    if not isinstance(collector, pytest.Module):
        return
    if collector.config.getoption("importmode", None) != "importlib":
        return
    if not syspath.enabled(collector.config):
        return
    changed = syspath.change(before, sys.path)
    if changed:
        sys.path[:] = before
        setattr(collector, syspath.IMPORT_CHANGE, changed)


@pytest.fixture(scope="module", autouse=True)
def _module_leaves_no_database_open():
    """Fail the module that leaves SQLite files open: an app or engine it
    built and never disposed (see zephyrex.testing.leaks). Autouse and
    module-scoped, so it is set up before the module's own fixtures and
    checks after they are all torn down."""
    from zephyrex.testing import leaks

    before = leaks.open_sqlite_files()
    yield
    leaked = leaks.module_leaks(before)
    if leaked:
        pytest.fail(leaks.describe(leaked), pytrace=False)


def _build_test_server(db_prefix: str, extensions: str = _CORE_TEST_EXTENSIONS):
    """Build a FastAPI test app with the given database prefix and extensions.

    Shared bootstrap sequence used by both ``server`` and ``mock_server``
    fixtures so the initialization logic lives in one place.
    """
    prepare_test_registry()
    from zephyrex.lib.Environment import refresh_settings

    refresh_settings()

    logger.debug("Setting up Python path...")
    setup_python_path()

    from zephyrex.app import instance

    return instance(db_prefix=db_prefix, extensions=extensions)


@pytest.fixture(scope="session")
def mock_server():
    """
    Get a server for testing.
    This fixture handles database setup through the normal app initialization.
    Each xdist worker gets its own database to avoid conflicts.

    Note: This fixture is for core system tests. Extension tests should use
    AbstractEXTTest.extension_server for proper isolation.
    """
    worker_id = os.environ.get("PYTEST_XDIST_WORKER", "main")
    db_prefix = f"mock.{worker_id}"

    logger.debug(
        f"Worker {worker_id}: Setting up mock server with db_prefix={db_prefix}"
    )

    app = _build_test_server(db_prefix)

    logger.debug(f"Worker {worker_id}: Mock server initialization complete")

    yield TestClient(app)
    dispose_test_app(app)


@pytest.fixture(scope="session")
def server():
    """
    Get a server for testing.
    This fixture handles database setup through the normal app initialization.
    Each xdist worker gets its own database to avoid conflicts.

    Note: This fixture is for core system tests. Extension tests should use
    AbstractEXTTest.extension_server for proper isolation.
    """
    worker_id = os.environ.get("PYTEST_XDIST_WORKER", "main")
    db_prefix = f"test.{worker_id}"

    logger.debug(f"Worker {worker_id}: Setting up server with db_prefix={db_prefix}")

    app = _build_test_server(db_prefix)
    test_client = TestClient(app)
    _set_test_model_registry(app.state.model_registry)

    logger.debug(f"Worker {worker_id}: Server initialization complete")

    yield test_client
    dispose_test_app(app)


@pytest.fixture(scope="session")
def model_registry(server):
    """Get the isolated model registry from the server for testing."""
    if not hasattr(server.app.state, "model_registry"):
        raise RuntimeError(
            "No isolated model registry found on server.app.state. Tests must use the server fixture."
        )
    return server.app.state.model_registry


@pytest.fixture(scope="function")
def db(model_registry):
    """Get a database session for testing with automatic cleanup"""
    # Use context manager for automatic session cleanup
    with model_registry.database_manager._get_db_session() as session:
        yield session
    # Context manager handles cleanup automatically


@pytest.fixture(scope="function")
def isolated_server():
    """
    Create an isolated server for individual test functions.
    Each test gets a completely fresh environment with its own database and model registry.
    Use this for tests that need complete isolation from other tests.

    Note: Uses test.isolated.{worker_id}.database.db to avoid database conflicts across xdist workers.
    """
    prepare_test_registry()

    from zephyrex.app import instance

    # Use worker-specific prefix for isolated tests to avoid conflicts across xdist workers
    worker_id = os.environ.get("PYTEST_XDIST_WORKER", "main")
    db_prefix = f"test.isolated.{worker_id}"

    app = instance(db_prefix=db_prefix, extensions=_CORE_TEST_EXTENSIONS)
    test_client = TestClient(app)

    yield test_client
    dispose_test_app(app)


@pytest.fixture(scope="function")
def isolated_extension_server():
    """
    Create an isolated server for extension testing.
    This fixture allows tests to specify which extensions to load.

    Usage:
        def test_with_payment_extension(isolated_extension_server):
            server = isolated_extension_server("payment")
            # Test with only payment extension loaded

    Each call gets its own database, test.{extension}.{worker}.{8 hex}, deleted
    after the test with the app disposed: nothing one test leaves in it reaches
    the next.
    """
    # Get worker ID for database isolation
    worker_id = os.environ.get("PYTEST_XDIST_WORKER", "main")

    built = []

    def _create_server(extensions: str = ""):
        prepare_test_registry()

        from zephyrex.app import instance

        # A fresh database per call: test.{extension}.{worker}.{8 hex}. One
        # file per extension and worker carried rows, settings and provider
        # instances from earlier tests into the next "isolated" one (a root
        # rotation link reached SMTP2go where SendGrid was configured).
        first_extension = extensions.split(",")[0].strip() if extensions else "isolated"
        db_prefix = f"test.{first_extension}.{worker_id}.{uuid.uuid4().hex[:8]}"

        app = instance(db_prefix=db_prefix, extensions=extensions)
        built.append(app)
        return TestClient(app)

    yield _create_server
    for app in built:
        dispose_test_app(app)
        remove_test_database(app)


@pytest.fixture(scope="session")
def admin_a(server):
    """Admin user for team_a"""
    return make_admin_a(server)


@pytest.fixture(scope="session")
def team_a(server, admin_a):
    """Create team_a for testing"""
    return make_team_a(server, admin_a)


@pytest.fixture(scope="session")
def admin_b(server):
    """Admin user for team_b"""
    return make_admin_b(server)


@pytest.fixture(scope="session")
def team_b(server, admin_b):
    """Create team_b for testing"""
    return make_team_b(server, admin_b)


@pytest.fixture(scope="session")
def user_b(server, team_b):
    """Regular user for team_b"""
    return make_user_b(server, team_b)


@pytest.fixture(scope="session")
def mod_b_role(server, admin_a, team_b):
    """Moderator role for team_b"""
    return make_mod_b_role(server, admin_a, team_b)


@pytest.fixture(scope="session")
def mod_b(server, admin_b, team_b, mod_b_role):
    """Moderator user for team_b"""
    return make_mod_b(server, admin_b, team_b, mod_b_role)


@pytest.fixture(scope="session")
def team_p(server):
    """Create parent team_p for testing"""
    return create_team(server, env("SYSTEM_ID"), name="Team Parent")


@pytest.fixture(scope="session")
def admin_p(server, team_p):
    """Admin user for parent team_p"""
    user = create_user(
        server,
        email=generate_test_email("admin_p"),
        first_name="Admin",
        last_name="P",
    )
    add_user_to_team(server, user.id, team_p.id, env("ADMIN_ROLE_ID"))
    return user


@pytest.fixture(scope="session")
def mod_p_role(server, admin_p, team_p):
    """Create team-scoped moderator role for team_p"""
    return create_role(
        server,
        admin_p.id,
        team_p.id,
        name="moderator_p",
        friendly_name="Parent Team Moderator",
        parent_id=env("USER_ROLE_ID"),
    )


@pytest.fixture(scope="session")
def mod_p(server, admin_p, team_p, mod_p_role):
    """Moderator user for parent team_p"""
    user = create_user(
        server,
        email=generate_test_email("mod_p"),
        first_name="Mod",
        last_name="P",
    )
    add_user_to_team(server, user.id, team_p.id, mod_p_role.id, requester_id=admin_p.id)
    return user


@pytest.fixture(scope="session")
def user_p(server, team_p, admin_p):
    """Regular user for parent team_p"""
    user = create_user(
        server,
        email=generate_test_email("user_p"),
        first_name="User",
        last_name="P",
    )
    add_user_to_team(
        server, user.id, team_p.id, env("USER_ROLE_ID"), requester_id=admin_p.id
    )
    return user


@pytest.fixture(scope="session")
def team_c(server, team_p):
    """Create child team_c that belongs to parent team_p"""
    return create_team(server, env("SYSTEM_ID"), name="Team Child", parent_id=team_p.id)


@pytest.fixture(scope="session")
def admin_c(server, team_c):
    """Admin user for child team_c"""
    user = create_user(
        server,
        email=generate_test_email("admin_c"),
        first_name="Admin",
        last_name="C",
    )
    add_user_to_team(server, user.id, team_c.id, env("ADMIN_ROLE_ID"))
    return user


@pytest.fixture(scope="session")
def mod_c_role(server, admin_p, team_c):
    """Create team-scoped moderator role for team_c"""
    # A team's role is made by its own admins (TeamAuthority is
    # per team); admin_p administers team_p only, so this is the server's.
    return create_role(
        server,
        env("SYSTEM_ID"),
        team_c.id,
        name="moderator_c",
        friendly_name="Child Team Moderator",
        parent_id=env("USER_ROLE_ID"),
    )


@pytest.fixture(scope="session")
def mod_c(server, admin_p, team_c, mod_c_role):
    """Moderator user for child team_c"""
    user = create_user(
        server,
        email=generate_test_email("mod_c"),
        first_name="Mod",
        last_name="C",
    )
    # Written by the server: admin_p is no member of team_c.
    add_user_to_team(server, user.id, team_c.id, mod_c_role.id)
    return user


@pytest.fixture(scope="session")
def user_c(server, team_c, admin_p):
    """Regular user for child team_c"""
    user = create_user(
        server,
        email=generate_test_email("user_c"),
        first_name="User",
        last_name="C",
    )
    # Written by the server: admin_p is no member of team_c.
    add_user_to_team(server, user.id, team_c.id, env("USER_ROLE_ID"))
    return user
