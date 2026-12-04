import base64
import os
import shutil
import sys
import tempfile
import time
import uuid
from pathlib import Path
from types import NoneType
from typing import Annotated, Any, Dict, List, Tuple, get_args, get_origin, ForwardRef

pytest_plugins = ["conftest_serial"]

# Test-only crypto material. Set BEFORE any application imports so the
# ``AppSettings`` model picks them up. PyJWT 2.10+ raises
# ``InsecureKeyLengthWarning`` on a sub-32-byte HMAC key and the framework's
# verify path requires ``aud``/``iss``; the defaults below let the test
# suite mint and verify tokens consistently across xdist workers.
os.environ["JWT_SECRET"] = "test-jwt-secret-32-bytes-or-more-aaaaaa"
os.environ["JWT_AUDIENCE"] = "test-aud"
os.environ["JWT_ISSUER"] = "test-iss"
# A Fernet key (real 32-byte URL-safe base64) so encryption-at-rest
# paths can round-trip in tests without real key management.
# Generated with ``Fernet.generate_key()`` and committed verbatim — this
# is a TEST key only and never goes near production.
os.environ.setdefault(
    "FRAMEWORK_FERNET_KEY", "dPbIi4wddZvgNsXb56oKvAyHPxbKBT8sSpOKGTPrI_A="
)
os.environ.setdefault("ALLOW_PLAINTEXT_SECRETS", "true")
# A non-default ROOT_API_KEY so `_enforce_production_fail_closed` sees
# something other than the "n0ne" sentinel if any test happens to flip
# ENVIRONMENT to production.
os.environ.setdefault("ROOT_API_KEY", "test-root-api-key")
os.environ.setdefault("SEED_DATA", "true")
os.environ.setdefault("ALLOWED_DOMAINS", "*")
os.environ.setdefault("DATABASE_SSL", "disable")
# bcrypt's lowest cost. The production default (12) spends about a quarter of
# a second on every hash and every check, and the suite makes and signs in
# thousands of users. Read once, when BLL_Auth is imported, so it is set here.
# The default itself is tested on AppSettings, and the sign-in tests prove the
# checks are made (the dummy hash for an unknown user), not how long they take.
os.environ.setdefault("BCRYPT_ROUNDS", "4")

# Every run keeps its SQLite files in a directory of its own. Database names
# are fixed per extension and worker, so in a shared temp dir a run reopened
# whatever an earlier (or a concurrent) run left there and inherited its rows.
# The controller makes the directory; xdist workers inherit it through the
# environment; pytest_sessionfinish removes it.
_RUN_DIR_ENV = "ZEPHYREX_TEST_RUN_DIR"
if os.environ.get("PYTEST_XDIST_WORKER") is None:
    os.environ[_RUN_DIR_ENV] = tempfile.mkdtemp(prefix="zephyrex-tests.")
os.environ["DATABASE_PATH"] = os.environ[_RUN_DIR_ENV]

# Set APP_EXTENSIONS so the global settings singleton includes the
# extensions the test suite exercises. Without this, the empty default
# means tests that boot servers without explicit extensions= get no
# extensions, and the payment extension's @extension_model side effect
# contaminates UserModel with columns the core DB doesn't have.
os.environ.setdefault(
    "APP_EXTENSIONS",
    "metadata,auth_lockout,auth_recovery_questions,auth_invitations,"
    "auth_session,acl_rbac,payment,auth_mfa,email,auth_device_pairing,"
    "auth_magic_link,database_memory,meta_logging,quota",
)

import pytest
from faker import Faker
from fastapi.testclient import TestClient
from filelock import FileLock, Timeout
from pydantic import BaseModel as PydanticBaseModel

# IMPORTANT: Set APP_EXTENSIONS BEFORE any application imports
# Don't set globally - let fixtures handle environment isolation
# This allows both core tests (APP_EXTENSIONS="") and extension tests (APP_EXTENSIONS="ext_name") to work independently

# Setup paths correctly - follow Server.py pattern
src_path = Path(__file__).resolve().parent
project_root = src_path.parent


# Canonical list of companion extensions required by every test server.
# Both conftest._CORE_TEST_EXTENSIONS and AbstractEXTTest._COMPANIONS
# derive from this single tuple — do not duplicate.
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

faker = Faker()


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


# =============================================================================
# PYTEST-XDIST WORKER COORDINATION
# =============================================================================
# When running with pytest-xdist (-n N), each worker runs in a separate process.
# This can cause race conditions when multiple workers try to:
# 1. Initialize/migrate the database simultaneously
# 2. Create session-scoped fixtures that depend on shared database state
#
# The following hooks ensure proper coordination between workers.
# =============================================================================


# =============================================================================
# EXTERNAL API TEST MARKERS (Item 15)
# =============================================================================
# Two markers govern external-API tests:
#   @pytest.mark.external_api(provider="stripe")
#       Marks a test that requires real (sandbox) credentials. If the
#       credentials are absent, the test is automatically xfailed with a
#       clear reason naming the missing env vars; if they are present, the
#       test runs end-to-end against the sandbox.
#   @pytest.mark.external_smoke
#       Marks a test that deliberately runs without credentials and asserts
#       the framework's no-credentials path surfaces correctly.
#
# See src/extensions/EXT.Test.External.md for the operator-facing contract.
# =============================================================================

# Mapping from provider name to the env vars that, if present, would unblock
# its sandbox tests. Extensions add their providers via
# ``register_external_api_provider`` at import time (typically from the
# extension's own conftest.py). The defaults shipped here cover the
# providers the framework ships with itself.
EXTERNAL_API_PROVIDER_ENV_VARS: Dict[str, List[str]] = {
    # Stripe sandbox — secret key and a webhook signing secret for inbound
    # tests (Item 5). Both must be set for a sandbox test to run.
    "stripe": ["STRIPE_API_KEY", "STRIPE_WEBHOOK_SECRET"],
    # Square sandbox — access token for API calls.
    "square": ["SQUARE_ACCESS_TOKEN"],
    # PayPal sandbox — client ID and secret for API calls.
    "paypal": ["PAYPAL_CLIENT_ID", "PAYPAL_SECRET"],
    # Moneris testing — the API authenticates with an API key, not the store id.
    "moneris": ["MONERIS_API_KEY", "MONERIS_MERCHANT_ID"],
    # Helcim — API token.
    "helcim": ["HELCIM_API_TOKEN"],
    # Kanka (wiki) — a campaign-scoped token and that campaign's id.
    "kanka": ["KANKA_API_TOKEN", "KANKA_CAMPAIGN_ID"],
    # Twilio test credentials (sms): they send nothing and charge nothing.
    "twilio_test": ["TWILIO_TEST_ACCOUNT_SID", "TWILIO_TEST_AUTH_TOKEN"],
    # Media catalogues: a Google key with the YouTube Data API enabled, and
    # a TMDb v3 key or v4 read access token.
    "youtube": ["YOUTUBE_API_KEY"],
    "tmdb": ["TMDB_API_KEY"],
    # Messaging round trips: a bot and a channel or chat set aside for tests.
    "slack_test": ["SLACK_BOT_TOKEN", "SLACK_TEST_CHANNEL"],
    "discord_test": ["DISCORD_BOT_TOKEN", "DISCORD_TEST_CHANNEL"],
    "telegram_test": ["TELEGRAM_BOT_TOKEN", "TELEGRAM_TEST_CHAT"],
    # Wearable: a Fitbit test account's OAuth access token.
    "fitbit": ["FITBIT_ACCESS_TOKEN"],
    # Cloud storage round trips: a bucket and a Nextcloud account for tests.
    "s3_test": ["S3_ACCESS_KEY_ID", "S3_SECRET_ACCESS_KEY", "S3_BUCKET"],
    "nextcloud_test": ["NEXTCLOUD_URL", "NEXTCLOUD_USERNAME", "NEXTCLOUD_APP_PASSWORD"],
    # Math: a Wolfram|Alpha AppID (the free developer tier).
    "wolfram_alpha": ["WOLFRAM_ALPHA_APPID"],
    # Social: test accounts, read only (profile and recent posts).
    "x_test": ["X_ACCESS_TOKEN"],
    "facebook_test": ["FACEBOOK_PAGE_TOKEN", "FACEBOOK_PAGE_ID"],
    "instagram_test": ["INSTAGRAM_ACCESS_TOKEN", "INSTAGRAM_USER_ID"],
    "threads_test": ["THREADS_ACCESS_TOKEN"],
    "tiktok_test": ["TIKTOK_ACCESS_TOKEN"],
    "postiz_test": ["POSTIZ_API_KEY", "POSTIZ_INTEGRATION_ID"],
    # Calendar: test accounts, read only.
    "google_calendar_test": ["GOOGLE_CALENDAR_TOKEN"],
    "microsoft_calendar_test": ["MICROSOFT_GRAPH_TOKEN"],
    "calendly_test": ["CALENDLY_TOKEN"],
    # Web search: a Brave Search API key, and a SearXNG server with JSON output.
    "brave_test": ["BRAVE_SEARCH_API_KEY"],
    "searxng_test": ["SEARXNG_URL"],
    # 3D printing: test printers on a LAN this machine may reach (their hosts
    # also listed in EGRESS_ALLOWED_HOSTS), read only.
    "octoprint_test": ["OCTOPRINT_URL", "OCTOPRINT_API_KEY"],
    "moonraker_test": ["MOONRAKER_URL"],
    "prusalink_test": ["PRUSALINK_URL", "PRUSALINK_PASSWORD"],
    # Crypto: funded test-network wallets (each pays itself a dust amount).
    "bitcoin_testnet_wallet": ["BITCOIN_TESTNET_WIF"],
    "sepolia_wallet": ["SEPOLIA_PRIVATE_KEY", "SEPOLIA_RPC_URL"],
    "solana_devnet_wallet": ["SOLANA_DEVNET_SECRET"],
    # E-commerce: test stores (or sandboxes), read only.
    "shopify_store": ["SHOPIFY_TOKEN", "SHOPIFY_SHOP"],
    "woocommerce_store": ["WOOCOMMERCE_KEY", "WOOCOMMERCE_SECRET", "WOOCOMMERCE_URL"],
    "etsy_store": [
        "ETSY_KEYSTRING",
        "ETSY_SHARED_SECRET",
        "ETSY_REFRESH_TOKEN",
        "ETSY_SHOP_ID",
    ],
    "ebay_store": [
        "EBAY_CLIENT_ID",
        "EBAY_CLIENT_SECRET",
        "EBAY_REFRESH_TOKEN",
        "EBAY_ENVIRONMENT",
    ],
    "amazon_store": [
        "AMAZON_LWA_CLIENT_ID",
        "AMAZON_LWA_CLIENT_SECRET",
        "AMAZON_REFRESH_TOKEN",
        "AMAZON_SELLER_ID",
    ],
    "walmart_store": ["WALMART_CLIENT_ID", "WALMART_CLIENT_SECRET"],
    "aliexpress_store": [
        "ALIEXPRESS_APP_KEY",
        "ALIEXPRESS_APP_SECRET",
        "ALIEXPRESS_ACCESS_TOKEN",
    ],
    # AI: real keys, each live test making one short call.
    "openai_key": ["OPENAI_API_KEY"],
    # Fine-tuning: lists the account's jobs and the newest job's events (no spend).
    "openai_fine_tuning": ["OPENAI_API_KEY"],
    "anthropic_key": ["ANTHROPIC_API_KEY"],
    "gemini_key": ["GEMINI_API_KEY"],
    "elevenlabs_key": ["ELEVENLABS_API_KEY"],
    # SendGrid sandbox.
    "sendgrid": ["SENDGRID_API_KEY"],
    # Twilio sandbox.
    "twilio": ["TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN"],
    # GitHub — for federated tests against a sandbox account.
    "github": ["GITHUB_TOKEN"],
    # InfluxDB — time-series database. Tests against a live InfluxDB
    # instance (1.x or 2.x) are gated on these vars.
    "influxdb": ["INFLUXDB_URL", "INFLUXDB_TOKEN"],
    # ERPNext (erp): a site and the API key pair of a System Manager there
    # (who may list DocTypes); the tests make and remove their own ToDos.
    "erpnext": ["ERPNEXT_URL", "ERPNEXT_API_KEY", "ERPNEXT_API_SECRET"],
}


def register_external_api_provider(name: str, env_vars: List[str]) -> None:
    """Register a provider's sandbox env-var requirements.

    Extensions that ship their own external-API tests call this from their
    conftest.py (or from a top-level extension fixture file) to extend the
    default mapping above. Idempotent: re-registering a provider replaces
    its env-var list.
    """
    EXTERNAL_API_PROVIDER_ENV_VARS[name] = list(env_vars)


def requires_sandbox_credentials(provider: str) -> Tuple[bool, str]:
    """Return ``(has_creds, reason)`` for a provider's sandbox credentials.

    ``has_creds`` is True iff every env var in the provider's mapping is
    set to a non-empty value. ``reason`` is the xfail/skip message to
    display when ``has_creds`` is False — it names the missing env vars
    so the operator knows what to set.
    """
    env_vars = EXTERNAL_API_PROVIDER_ENV_VARS.get(provider)
    if env_vars is None:
        return (
            False,
            (
                f"unknown external-api provider {provider!r}; register it "
                f"via conftest.register_external_api_provider(name, env_vars)"
            ),
        )
    missing = [v for v in env_vars if not os.environ.get(v)]
    if missing:
        return (
            False,
            (
                f"missing sandbox credentials for {provider!r}: set "
                f"{', '.join(missing)} to enable this test"
            ),
        )
    return True, ""


def pytest_collection_modifyitems(config, items):
    """Auto-xfail external_api tests when sandbox credentials are absent.

    Tests marked ``@pytest.mark.external_api(provider="stripe")`` get an
    automatic ``xfail(strict=False)`` when the provider's env vars are
    missing — they still run but a missing-credential failure becomes an
    xfail-pass rather than a hard fail.

    Tests marked ``@pytest.mark.external_smoke`` are unconditional — they
    deliberately exercise the no-credentials path.
    """
    import pytest as _pytest

    for item in items:
        marker = item.get_closest_marker("external_api")
        if marker is None:
            continue
        provider = marker.kwargs.get("provider") or (
            marker.args[0] if marker.args else None
        )
        if not provider:
            continue
        has_creds, reason = requires_sandbox_credentials(provider)
        if not has_creds:
            item.add_marker(_pytest.mark.xfail(reason=reason, strict=False))


def pytest_configure(config):
    """
    Called after command line options have been parsed and all plugins are loaded.

    For xdist workers, we use file locking to ensure only one worker initializes
    the database at a time. Other workers wait until initialization is complete.
    """
    # Register the Item 15 external-API markers if the loaded ini hasn't
    # already declared them. Idempotent — pytest tolerates duplicate
    # addinivalue_line calls.
    config.addinivalue_line(
        "markers",
        (
            "external_api(provider): test requires real sandbox credentials "
            "for the named provider; auto-xfailed when credentials are absent"
        ),
    )
    config.addinivalue_line(
        "markers",
        (
            "external_smoke: smoke test that runs without credentials and "
            "asserts the no-credentials configuration-failure path surfaces"
        ),
    )

    # Check if we're running with xdist
    worker_id = os.environ.get("PYTEST_XDIST_WORKER")

    if worker_id is not None:
        # We're running as an xdist worker
        # Use a file lock to coordinate database initialization
        lock_file = src_path / ".pytest_db_init.lock"
        ready_file = src_path / ".pytest_db_ready"

        lock = FileLock(lock_file, timeout=180)  # 3 minute timeout

        try:
            # Try to acquire the lock (non-blocking first check)
            with lock:
                if not ready_file.exists():
                    # We're the first worker - mark that we'll do initialization
                    # The actual initialization happens in fixtures, but we create
                    # the ready file after acquiring the lock to signal other workers
                    pass
                # Even if ready file exists, we continue - initialization happens in fixtures
        except Timeout:
            # Another worker is holding the lock for too long
            # This shouldn't happen normally, but we continue anyway
            pass
    else:
        # We're the main process (controller) or running without xdist
        # Clean up any stale lock/ready files from previous runs
        lock_file = src_path / ".pytest_db_init.lock"
        ready_file = src_path / ".pytest_db_ready"

        for f in [lock_file, ready_file]:
            if f.exists():
                try:
                    f.unlink()
                except OSError:
                    pass


def pytest_sessionfinish(session, exitstatus):
    """
    Called after whole test run finished.
    Clean up coordination files.
    """
    worker_id = os.environ.get("PYTEST_XDIST_WORKER")

    # Only the controller or single-process run should clean up
    if worker_id is None:
        cleanup_files = [
            src_path / ".pytest_db_init.lock",
            src_path / ".pytest_db_ready",
            src_path / ".pytest_mock_db_init.lock",
            src_path / ".pytest_mock_db_ready",
            src_path / ".pytest_server_db_init.lock",
            src_path / ".pytest_server_db_ready",
        ]

        for f in cleanup_files:
            if f.exists():
                try:
                    f.unlink()
                except OSError:
                    pass

        shutil.rmtree(os.environ[_RUN_DIR_ENV], ignore_errors=True)


# Add project root and src directories to path
if str(src_path) not in sys.path:
    sys.path.insert(0, str(src_path))
if str(project_root) not in sys.path:
    sys.path.insert(0, str(project_root))

from zephyrex.lib.Environment import env
from zephyrex.lib.Logging import logger
from zephyrex.pydantic2.registry import BaseModel as FrameworkBaseModel

from zephyrex.pydantic2.sqlalchemy import prepare_test_registry

prepare_test_registry()


@pytest.fixture(autouse=True)
def _reset_rate_limit_counts_between_tests():
    """Each test starts with no requests counted against the rate limits.

    Every test drives the apps from the same test-client address, so counts
    left by earlier tests (e.g. registrations) would throttle later ones.
    Policies stay registered: the session-scoped apps registered them at
    build time.
    """
    from zephyrex.lib.InboundSecurity import reset_rate_limit_counts

    reset_rate_limit_counts()


@pytest.fixture(autouse=True)
def _reset_gql_contribution_registry_between_tests():
    """Every test starts and ends with a clean process-wide GraphQL contribution
    registry.

    ``_GLOBAL_CONTRIBUTION_REGISTRY`` accumulates field/type/dataloader
    contributions as schemas are built (server fixtures, ``ModelRegistry.commit``,
    ``GraphQLManager.create_schema``). Under xdist a leftover contribution from a
    prior test on the worker poisons a later schema build — UnresolvedFieldTypeError
    / schema-conversion failures that surface intermittently in whichever test
    happens to build a schema next (Pydantic_test, Pydantic2Strawberry_test,
    MCP_security_test, ...). Reset per test so every schema build owns its state —
    the established per-test-isolation pattern.
    """
    from zephyrex.pydantic2.strawberry import reset_gql_contribution_registry

    reset_gql_contribution_registry()
    yield
    reset_gql_contribution_registry()


# Import all required functions from Server directly
from zephyrex.app import setup_python_path

# Don't import global session directly - use self.db_manager.get_session() pattern
from zephyrex.logic.BLL_Auth import (
    RoleModel,
    TeamModel,
    UserCredentialManager,
    UserModel,
    UserTeamModel,
)

# No mocker fixture needed - we use real implementations instead of mocking


logger.debug(f"Added to sys.path: {src_path}, {project_root}")

MODEL_BASE_CLASSES: Tuple[type, ...] = tuple(
    {base for base in (FrameworkBaseModel, PydanticBaseModel) if base is not None}
)


def _annotation_includes_model(annotation: Any) -> bool:
    """Return True when the provided annotation references a model type."""
    if annotation is None:
        return False

    if isinstance(annotation, ForwardRef):
        return True

    origin = get_origin(annotation)
    if origin is Annotated:
        annotated_args = get_args(annotation)
        return bool(annotated_args) and _annotation_includes_model(annotated_args[0])

    if origin is None:
        return isinstance(annotation, type) and any(
            issubclass(annotation, model_base) for model_base in MODEL_BASE_CLASSES
        )

    return any(
        _annotation_includes_model(arg)
        for arg in get_args(annotation)
        if arg is not NoneType
    )


def is_relationship_field(model_field: Any) -> bool:
    """Determine whether a Pydantic model field represents a relationship."""
    annotation = getattr(model_field, "annotation", None)
    return _annotation_includes_model(annotation)


def get_field_test_candidates(model_class: Any) -> List[str]:
    """Return scalar field names that qualify for field selection tests.

    Write-only fields (``Field(exclude=True)``) are never readable, so they
    are not selectable response fields.
    """
    if not hasattr(model_class, "model_fields"):
        return []

    candidates: List[str] = []
    for field_name, model_field in model_class.model_fields.items():
        if field_name.startswith("_") or model_field.exclude:
            continue
        if is_relationship_field(model_field):
            continue
        candidates.append(field_name)
    return candidates


def pytest_generate_tests(metafunc):
    """Generate test parameters for parameterized tests."""

    # Handle field parameterization for GET field tests
    if "field_name" in metafunc.fixturenames:
        test_class = metafunc.cls

        # Check if it's an EP test with field testing
        if test_class and (
            "test_GET_200_fields" in metafunc.function.__name__
            or "test_GET_200_list_fields" in metafunc.function.__name__
            or "test_POST_201_fields" in metafunc.function.__name__
            or "test_PUT_200_fields" in metafunc.function.__name__
            or "test_GET_200_search_fields" in metafunc.function.__name__
        ):
            # Get the model class to extract fields from
            model_class = None

            # Try to get model class from class_under_test
            if hasattr(test_class, "class_under_test") and test_class.class_under_test:
                model_class = test_class.class_under_test

            # Try to infer from entity_name
            elif hasattr(test_class, "entity_name") and test_class.entity_name:
                try:
                    # Convert entity_name to model class name
                    import stringcase

                    model_name = f"{stringcase.pascalcase(test_class.entity_name)}Model"

                    # Try to import from common BLL modules
                    for module_name in [
                        "zephyrex.logic.BLL_Auth",
                        f"zephyrex.logic.BLL_{stringcase.pascalcase(test_class.entity_name)}",
                    ]:
                        try:
                            module = __import__(module_name, fromlist=[model_name])
                            model_class = getattr(module, model_name)
                            break
                        except (ImportError, AttributeError):
                            continue
                except Exception:
                    pass

            if model_class and hasattr(model_class, "model_fields"):
                # Generate parameter for each field in the model
                field_names = get_field_test_candidates(model_class)

                if field_names:
                    metafunc.parametrize("field_name", field_names)
                else:
                    import warnings

                    warnings.warn(
                        f"{test_class.__name__}: No valid fields found for field testing",
                        UserWarning,
                    )
            else:
                import warnings

                warnings.warn(
                    f"{test_class.__name__}: Model class not found for field testing - set class_under_test or entity_name",
                    UserWarning,
                )

    # Handle search parameterization for both BLL and EP tests
    if (
        "search_field" in metafunc.fixturenames
        and "search_operator" in metafunc.fixturenames
    ):
        # Get the test class
        test_class = metafunc.cls

        # Check if it's a BLL test with generate_search_test_parameters
        if test_class and hasattr(test_class, "generate_search_test_parameters"):
            # BLL tests should have class_under_test
            if (
                not hasattr(test_class, "class_under_test")
                or not test_class.class_under_test
            ):
                import warnings

                warnings.warn(
                    f"{test_class.__name__}: class_under_test not defined - search tests will not be parameterized",
                    UserWarning,
                )
                return

            params = test_class.generate_search_test_parameters()
            if params:
                metafunc.parametrize("search_field,search_operator", params)

        # Check if it's an EP test that needs search parameterization
        elif test_class and "test_POST_200_search" in metafunc.function.__name__:
            # Import here to avoid circular imports
            from zephyrex.logic.AbstractBLLTest import AbstractBLLTest

            # EP tests should have class_under_test set to the model
            if (
                not hasattr(test_class, "class_under_test")
                or not test_class.class_under_test
            ):
                import warnings

                warnings.warn(
                    f"{test_class.__name__}: class_under_test not defined - search tests will not be parameterized",
                    UserWarning,
                )
                return

            # Create a temporary class to use BLL's parameter generation
            class TempBLL(AbstractBLLTest):
                @classmethod
                def get_model_class(cls, entity_name=None):
                    return test_class.class_under_test

            params = TempBLL.generate_search_test_parameters()
            if params:
                metafunc.parametrize("search_field,search_operator", params)

    # Handle includes test parameterization for EP tests
    if (
        "test_GET_200_includes" in metafunc.function.__name__
        or "test_GET_200_list_includes" in metafunc.function.__name__
        or "test_POST_200_search_includes" in metafunc.function.__name__
    ):
        test_class = metafunc.cls
        if test_class and hasattr(test_class, "_get_navigation_properties"):
            # Get navigation properties for the test class
            try:
                # Create a temporary instance to get navigation properties
                temp_instance = test_class()
                navigation_properties = temp_instance._get_navigation_properties()

                if navigation_properties:
                    test_params = navigation_properties
                    param_ids = []
                    for param in test_params:
                        if hasattr(param, "query"):
                            suffix = (
                                "-with-fields"
                                if getattr(param, "combine_with_fields", False)
                                else ""
                            )
                            param_ids.append(f"{param.query}{suffix}")
                        else:
                            param_ids.append(str(param))
                    metafunc.parametrize(
                        "navigation_property", test_params, ids=param_ids
                    )
                else:
                    # Parametrize with None so the test method can skip itself
                    metafunc.parametrize("navigation_property", [None])
            except Exception as e:
                logger.warning(
                    f"Error generating navigation property tests for {test_class.__name__}: {e}"
                )
                # Parametrize with None so the test method can skip itself
                metafunc.parametrize("navigation_property", [None])


# IMPORTANT: Configure test environment BEFORE any imports from the application
# Database setup is now handled automatically by the app instance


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
    """
    yield
    os.environ["JWT_SECRET"] = "test-jwt-secret-32-bytes-or-more-aaaaaa"
    os.environ["JWT_AUDIENCE"] = "test-aud"
    os.environ["JWT_ISSUER"] = "test-iss"
    from zephyrex.lib.Environment import refresh_settings

    refresh_settings()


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

    # Cleanup after all tests are done
    try:
        if hasattr(app.state, "DB"):
            db_manager = app.state.model_registry.database_manager
            if hasattr(db_manager, "cleanup_thread"):
                db_manager.cleanup_thread()
            if hasattr(db_manager, "dispose_all"):
                db_manager.dispose_all()
    except Exception as e:
        logger.debug(f"Error cleaning up server database manager: {e}")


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

    # Cleanup after test is done
    try:
        if hasattr(app.state, "DB"):
            db_manager = app.state.model_registry.database_manager
            if hasattr(db_manager, "cleanup_thread"):
                db_manager.cleanup_thread()
            if hasattr(db_manager, "dispose_all"):
                db_manager.dispose_all()
    except Exception as e:
        logger.debug(f"Error cleaning up isolated server database manager: {e}")


@pytest.fixture(scope="function")
def isolated_extension_server():
    """
    Create an isolated server for extension testing.
    This fixture allows tests to specify which extensions to load.

    Usage:
        def test_with_payment_extension(isolated_extension_server):
            server = isolated_extension_server("payment")
            # Test with only payment extension loaded

    Note: Uses test.{extension_name}.{worker_id}.database.db naming convention
    to avoid conflicts across xdist workers.
    """
    # Get worker ID for database isolation
    worker_id = os.environ.get("PYTEST_XDIST_WORKER", "main")

    def _create_server(extensions: str = ""):
        prepare_test_registry()

        from zephyrex.app import instance

        # Use extension name and worker ID for database prefix
        # This creates test.{extension_name}.{worker_id}.database.db instead of random files
        first_extension = extensions.split(",")[0].strip() if extensions else "isolated"
        db_prefix = f"test.{first_extension}.{worker_id}"

        return TestClient(instance(db_prefix=db_prefix, extensions=extensions))

    return _create_server


@pytest.fixture(scope="session")
def sandbox_credentials_for():
    """Return a callable ``(provider) -> Dict[str, str]`` mapping env vars to values.

    Item 15: tests that exercise real upstream calls run against sandbox or
    test-mode credentials. This fixture returns the env-var dict for the
    requested provider — empty when the credentials are absent, populated
    when they are set in the environment. Pair with the ``external_api``
    marker (which auto-xfails when creds are missing) so the test body can
    use the values directly without a presence check.

    Usage::

        @pytest.mark.external_api(provider="stripe")
        def test_real_stripe_call(sandbox_credentials_for):
            creds = sandbox_credentials_for("stripe")
            # creds is {"STRIPE_API_KEY": "sk_test_...", ...}
    """

    def _get(provider: str) -> Dict[str, str]:
        env_vars = EXTERNAL_API_PROVIDER_ENV_VARS.get(provider, [])
        return {v: os.environ.get(v, "") for v in env_vars}

    return _get


from conftest_factories import (  # noqa: F401
    UserWithJWT,
    add_user_to_team,
    authorize_user,
    bind_test_models,
    create_role,
    create_team,
    create_test_extension_server,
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
from conftest_http import local_http_server  # noqa: F401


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
    return create_role(
        server,
        admin_p.id,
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
    add_user_to_team(server, user.id, team_c.id, mod_c_role.id, requester_id=admin_p.id)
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
    add_user_to_team(
        server, user.id, team_c.id, env("USER_ROLE_ID"), requester_id=admin_p.id
    )
    return user
