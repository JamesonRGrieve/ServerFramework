# SPDX-License-Identifier: AGPL-3.0-or-later
import os
import shutil
import sys
import tempfile
from pathlib import Path
from types import NoneType
from typing import Annotated, Any, Dict, List, Tuple, get_args, get_origin, ForwardRef

# The shared fixtures (servers, database session, the admin/team users) are
# the packaged ones consumer apps load too, so the framework's own suite is
# what tests them. Loaded after this module runs, so after the environment
# below is set.
pytest_plugins = [
    "conftest_serial",
    "zephyrex.testing.fixtures",
    "zephyrex.testing.hangguard",
    "zephyrex.testing.completeness",
    "zephyrex.testing.dependencies",
]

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
# The step-up window (logic/BLL_Auth/recent_auth.py), a day: a module-scoped
# fixture's token is minted once and used for the module's whole run, which
# on a loaded runner takes longer than the production 15 minutes. The window
# itself is tested with a short one set per test.
os.environ.setdefault("STEP_UP_MAX_AGE_SECONDS", "86400")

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
from pydantic import BaseModel as PydanticBaseModel

src_path = Path(__file__).resolve().parent
project_root = src_path.parent

# =============================================================================
# EXTERNAL API TEST MARKERS (Item 15)
# =============================================================================
# Two markers govern external-API tests:
#   @pytest.mark.external_api(provider="stripe")
#       Marks a test that requires real (sandbox) credentials. If the
#       credentials are absent, the test is skipped, never run, with the
#       reason "live: credentials not set: <provider> (...)" naming the
#       missing env vars, and the run's summary counts it by provider; if
#       they are present, the test runs end-to-end against the sandbox.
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
    """Skip external_api tests when sandbox credentials are absent.

    Tests marked ``@pytest.mark.external_api(provider="stripe")`` are
    skipped when the provider's env vars are missing. They used to be
    marked ``xfail(strict=False)`` and still ran: each one called the real
    service with an empty key from every gate (a refused connection under
    the offline guard), and its xfail said nothing about the code. The skip
    reason starts "live: credentials not set", which the summary counts.

    Tests marked ``@pytest.mark.external_smoke`` are unconditional — they
    deliberately exercise the no-credentials path.
    """
    import pytest as _pytest

    from zephyrex.testing.tools import no_credentials_reason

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
            item.add_marker(
                _pytest.mark.skip(reason=no_credentials_reason(provider, reason))
            )


def pytest_terminal_summary(terminalreporter, exitstatus, config):
    """Count the skips a host could not avoid: tests whose tool it lacks,
    and live tests whose credentials it lacks. Printed on every run, "none"
    included, so lost coverage is never silent."""
    from zephyrex.testing.tools import counted_skips, skip_reason, summary_line

    reasons = [skip_reason(r) for r in terminalreporter.stats.get("skipped", [])]
    terminalreporter.write_line(summary_line(counted_skips(reasons)))
    terminalreporter.write_line(_registry_additions_line(terminalreporter.stats))


def _registry_additions_line(stats) -> str:
    """How many registry entries tests added (the registry guard counts
    them; phase 2 decides which may stay), and in how many tests."""
    from zephyrex.testing.fixtures import REGISTRY_ADDITIONS

    per_test = {}
    for reports in stats.values():
        for report in reports:
            for key, value in getattr(report, "user_properties", ()):
                if key == REGISTRY_ADDITIONS:
                    per_test[report.nodeid] = per_test.get(report.nodeid, 0) + value
    if not per_test:
        return "registry entries added by tests: none"
    return (
        f"registry entries added by tests: {sum(per_test.values())} "
        f"in {len(per_test)} tests"
    )


def pytest_configure(config):
    """Register the external-API markers."""
    # Register the Item 15 external-API markers if the loaded ini hasn't
    # already declared them. Idempotent — pytest tolerates duplicate
    # addinivalue_line calls.
    config.addinivalue_line(
        "markers",
        (
            "external_api(provider): test requires real sandbox credentials "
            "for the named provider; skipped (never run) when credentials are "
            "absent"
        ),
    )
    config.addinivalue_line(
        "markers",
        (
            "external_smoke: smoke test that runs without credentials and "
            "asserts the no-credentials configuration-failure path surfaces"
        ),
    )


def pytest_sessionfinish(session, exitstatus):
    """The controller (or a run without xdist) removes the run's databases."""
    if os.environ.get("PYTEST_XDIST_WORKER") is None:
        shutil.rmtree(os.environ[_RUN_DIR_ENV], ignore_errors=True)


# Add project root and src directories to path
if str(src_path) not in sys.path:
    sys.path.insert(0, str(src_path))
if str(project_root) not in sys.path:
    sys.path.insert(0, str(project_root))

from zephyrex.lib.Logging import logger
from zephyrex.pydantic2.registry import BaseModel as FrameworkBaseModel

from zephyrex.pydantic2.sqlalchemy import prepare_test_registry

prepare_test_registry()


@pytest.fixture(autouse=True)
def _offline_unless_live(request):
    """No test reaches beyond this machine unless ZEPHYREX_TEST_LIVE=1
    (zephyrex.testing.network.offline): a provider test stands in for its
    upstream, and a live one is marked ``@live``. The modules on
    NetworkProbes_test.STILL_PROBING are left as they are (GGUF: operator,
    2026-12-05)."""
    from zephyrex.testing.NetworkProbes_test import STILL_PROBING

    module = Path(str(request.node.path)).resolve()
    source_root = Path(__file__).resolve().parent
    try:
        relative = module.relative_to(source_root).as_posix()
    except ValueError:
        relative = ""
    if relative not in STILL_PROBING:
        request.getfixturevalue("offline")
    yield


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_setup(item):
    """Each test starts with no requests counted against the rate limits and
    no login failures or lockouts recorded.

    Every test drives the apps from the same test-client address, so counts
    and failures left by earlier tests (registrations, wrong-password tests)
    would throttle or lock out later ones. This runs before any of the
    test's fixtures, so a class- or module-scoped fixture that logs in sees
    a clean slate too; an autouse function fixture runs after them. Policies
    stay registered: the session-scoped apps registered them at build time.
    """
    from zephyrex.lib.InboundSecurity import (
        reset_lockout_state,
        reset_rate_limit_counts,
    )

    reset_rate_limit_counts()
    reset_lockout_state()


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
                    from zephyrex.lib import Naming

                    model_name = f"{Naming.pascalcase(test_class.entity_name)}Model"

                    # Try to import from common BLL modules
                    for module_name in [
                        "zephyrex.logic.BLL_Auth",
                        f"zephyrex.logic.BLL_{Naming.pascalcase(test_class.entity_name)}",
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


@pytest.fixture(scope="session")
def sandbox_credentials_for():
    """Return a callable ``(provider) -> Dict[str, str]`` mapping env vars to values.

    Item 15: tests that exercise real upstream calls run against sandbox or
    test-mode credentials. This fixture returns the env-var dict for the
    requested provider — empty when the credentials are absent, populated
    when they are set in the environment. Pair with the ``external_api``
    marker (which skips the test when creds are missing) so the test body can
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


@pytest.fixture(scope="module", autouse=True)
def _module_collects_its_cycles():
    """Run the cyclic collector once a module's fixtures are torn down, if
    the worker's memory grew (``zephyrex.testing.collection``).

    An autouse module fixture is set up before the module's own fixtures, so
    this runs after they are torn down."""
    yield
    collect_if_grown()


@pytest.hookimpl(wrapper=True)
def pytest_runtest_teardown():
    """The same after a test, at a wider step: a module that boots one app
    after another leaves them all in cycles until it ends."""
    try:
        return (yield)
    finally:
        collect_if_grown(TEST_STEP_MB)


from conftest_http import local_http_server  # noqa: F401
from zephyrex.testing.collection import (  # noqa: E402
    TEST_STEP_MB,
    collect_if_grown,
)
from zephyrex.testing.network import offline  # noqa: F401,E402

# Test modules import these from ``conftest``; they live in the packaged
# harness the plugin above loads.
from zephyrex.testing.factories import (  # noqa: F401,E402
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
from zephyrex.testing.fixtures import (  # noqa: F401,E402
    CORE_COMPANION_EXTENSIONS,
    get_test_model_registry,
)
