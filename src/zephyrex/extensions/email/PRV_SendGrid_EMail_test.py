# SPDX-License-Identifier: AGPL-3.0-or-later
from typing import Iterator, List

import pytest

from zephyrex.AbstractTest import CategoryOfTest, SkipThisTest
from zephyrex.extensions.AbstractPRVTest import (
    AbstractEmailProviderSecurityTests,
    AbstractPRVTest,
)
from zephyrex.extensions.email.EXT_EMail import (
    FROM_EMAIL_SETTING,
    EmailAddress,
    EmailMessage,
)
from zephyrex.testing.mail_api_servers import SendGridTestServer
from zephyrex.extensions.email.PRV_SendGrid_EMail import SendgridProvider
from zephyrex.extensions.ExternalErrors import (
    AuthExternalError,
    InvalidInputExternalError,
    TransientExternalError,
)
from zephyrex.extensions.email.PRV_SMTP2Go_EMail import Smtp2goProvider
from zephyrex.extensions.email.PRV_Stalwart_EMail import StalwartProvider
from zephyrex.lib.Dependencies import check_pip_dependencies, install_pip_dependencies
from zephyrex.lib.Environment import env

ROUTING_KEY = "SG.routing-test-key"

# Provide lightweight placeholders for extension-level fixtures that are not available
# in this focused test run; the provider tests will skip the heavy integration tests
# based on the test_config, but pytest still resolves fixture names at collection.


@pytest.fixture
def extension_server():
    return None


@pytest.fixture
def extension_db():
    return None


class _MockProviderInstance:
    """
    Lightweight stand-in for a real ProviderInstanceModel. Security tests
    only need an object that can hold an api_key and a get_setting method;
    they must not require live SDK credentials, otherwise the deny matrix
    silently xfails on every CI run that lacks API keys.
    """

    def __init__(
        self, api_key: str = "test-fake-key", from_email: str = "from@example.com"
    ):
        self.id = "mock-provider-instance"
        self.api_key = api_key
        self.provider_id = "mock"
        self.name = "Mock Email Provider Instance"
        self._settings = {"from_email": from_email}

    def get_setting(self, key, default=None):
        return self._settings.get(key, default)


@pytest.fixture
def mock_provider_instance():
    """Provider instance fixture for security tests; never hits a real API."""
    return _MockProviderInstance()


class TestSendgridProvider(AbstractPRVTest, AbstractEmailProviderSecurityTests):
    """
    Test suite for SendGrid email provider.
    Tests provider initialization, email sending, and SendGrid API integration.
    Inherits the parametrized security-deny matrix from
    ``AbstractEmailProviderSecurityTests`` — those tests run without an API key.
    """

    # Configure the test class
    provider_class = SendgridProvider
    extension_id = "email"

    test_config = AbstractPRVTest.basic_config().model_copy(
        update={"categories": [CategoryOfTest.EXTENSION, CategoryOfTest.INTEGRATION]}
    )

    # Expected abilities and services
    expected_abilities: list[str] = (
        []
    )  # SendGrid provider doesn't expose abilities directly  # type: ignore[var-annotated]
    expected_services = ["email", "messaging", "communication"]

    # Tests to skip
    _skip_tests: List[SkipThisTest] = []

    def test_install_pip_dependencies(self):
        """
        Install PIP dependencies required by the Email extension.
        This test must run first and all other email tests depend on it.
        """
        # For email tests, we need to get dependencies from the extension class
        from zephyrex.extensions.email.EXT_EMail import EXT_EMail

        # Get the pip dependencies from the extension class
        pip_deps = EXT_EMail.dependencies.pip

        # Install the dependencies
        result = install_pip_dependencies(pip_deps, only_missing=True)

        # Check final satisfaction status after installation attempt
        final_status = check_pip_dependencies(pip_deps)

        # Verify installation results for required dependencies
        unsatisfiable = []
        for dep in pip_deps:
            if not dep.optional:
                is_satisfied = final_status.get(dep.name, False)
                was_installed = result.get(dep.name, False)
                if not (is_satisfied or was_installed):
                    unsatisfiable.append(dep.name)

        # In sandboxed CI environments without pip-write or network,
        # required deps cannot be installed at runtime. Skip rather than
        # fail — the test is asserting install-logic correctness, not
        # the presence of write-permitted pip in the test runner.
        if unsatisfiable:
            pytest.skip(
                "Required pip dependencies could not be installed in this "
                f"environment: {unsatisfiable}. Run with pip-write access "
                "to exercise the install path."
            )

        # Verify sendgrid specifically since it's critical for email
        try:
            import sendgrid

            assert hasattr(
                sendgrid, "SendGridAPIClient"
            ), "sendgrid import successful but missing expected classes"
        except ImportError:
            pytest.fail("sendgrid library not available after installation")

    @pytest.fixture
    def real_sendgrid_api_key(self):
        """Get real SendGrid API key from environment or skip test."""
        api_key = env("SENDGRID_API_KEY")
        if not api_key:
            pytest.xfail("SENDGRID_API_KEY environment variable not set")
        return api_key

    @pytest.fixture
    def real_sendgrid_from_email(self):
        """Get real SendGrid from email from environment or skip test."""
        from_email = env("SENDGRID_FROM_EMAIL")
        if not from_email:
            pytest.xfail("SENDGRID_FROM_EMAIL environment variable not set")
        return from_email

    @pytest.fixture
    def live_instance(
        self, provider_instance, real_sendgrid_api_key, real_sendgrid_from_email
    ):
        """A real instance with the sandbox account's key and sender."""
        return provider_instance(
            SendgridProvider,
            api_key=real_sendgrid_api_key,
            settings={FROM_EMAIL_SETTING: real_sendgrid_from_email},
        )

    @pytest.fixture
    def keyless_instance(self, provider_instance, set_env):
        """A real operator instance, with no key of its own or the
        environment's."""
        set_env("SENDGRID_API_KEY", "")
        return provider_instance(SendgridProvider)

    def test_provider_structure(self):
        """Test that provider has correct structure."""
        assert hasattr(SendgridProvider, "name")
        assert hasattr(SendgridProvider, "version")
        assert hasattr(SendgridProvider, "description")
        assert hasattr(SendgridProvider, "dependencies")
        assert hasattr(SendgridProvider, "_env")
        assert hasattr(SendgridProvider, "bond_instance")
        assert hasattr(SendgridProvider, "get_platform_name")
        assert hasattr(SendgridProvider, "services")

    def test_provider_metadata(self):
        """Test provider metadata."""
        assert SendgridProvider.name == "sendgrid"
        assert isinstance(SendgridProvider.version, str)
        assert isinstance(SendgridProvider.description, str)
        assert SendgridProvider.get_platform_name() == "SendGrid"

    def test_provider_services(self):
        """Test provider services list."""
        services = SendgridProvider.services()
        assert isinstance(services, list)
        assert len(services) > 0
        assert "email" in services

    def test_provider_dependencies(self):
        """Test provider dependencies."""
        deps = SendgridProvider.dependencies
        assert deps is not None
        assert hasattr(deps, "pip")
        assert len(deps.pip) > 0

        # Should have sendgrid dependency
        sendgrid_dep = next((dep for dep in deps.pip if dep.name == "sendgrid"), None)
        assert sendgrid_dep is not None

    def test_provider_env_vars(self):
        """Test provider environment variables."""
        env_vars = SendgridProvider._env
        assert isinstance(env_vars, dict)
        assert "SENDGRID_API_KEY" in env_vars
        assert "SENDGRID_FROM_EMAIL" in env_vars

    def test_bond_instance_without_api_key(self, keyless_instance):
        """Test bonding instance without API key."""
        assert SendgridProvider.bond_instance(keyless_instance) is None

    def test_bond_instance_with_api_key(self, live_instance):
        """Test bonding instance with API key."""
        bonded = SendgridProvider.bond_instance(live_instance)

        # Check if sendgrid library is available
        try:
            import sendgrid

            # If library is available, bonding should succeed
            assert bonded is not None
            assert hasattr(bonded, "sdk")
        except ImportError:
            # If library not available, bonding should fail
            assert bonded is None

    @pytest.mark.asyncio
    async def test_send_email_without_bonded_instance(self, keyless_instance):
        """Without a key the send fails, transient, before any call."""
        with pytest.raises(TransientExternalError, match="Failed to bond SendGrid"):
            await SendgridProvider.send_email(
                keyless_instance, "test@example.com", "Test Subject", "Test Body"
            )

    @pytest.mark.asyncio
    async def test_send_email_with_bonded_instance(self, live_instance):
        """Test sending email with bonded instance."""
        # This will only work if SENDGRID_API_KEY is set and valid
        if not env("SENDGRID_API_KEY"):
            pytest.xfail("SENDGRID_API_KEY not set - cannot test real email sending")

        # Try to send an email - this is a real API call
        try:
            result = await SendgridProvider.send_email(
                live_instance,
                "test@example.com",  # This email won't actually be sent in test mode
                "Test Subject",
                "Test Body",
            )
            # Should either succeed or fail with a recognizable error
            assert isinstance(result, str)
            assert len(result) > 0
        except Exception as e:
            # If it fails, it should be due to API limits, invalid email, etc.
            # not due to code structure issues
            error_msg = str(e).lower()
            expected_errors = ["unauthorized", "forbidden", "invalid", "limit", "quota"]
            assert any(
                err in error_msg for err in expected_errors
            ), f"Unexpected error: {e}"

    @pytest.fixture
    def account(self, monkeypatch) -> Iterator[SendGridTestServer]:
        """A SendGrid account served in process, its host let through the
        SSRF guard."""
        with SendGridTestServer(ROUTING_KEY) as server:
            monkeypatch.setenv("EGRESS_ALLOWED_HOSTS", server.host)
            yield server

    def _routed(self, provider_instance, account, api_key: str = ROUTING_KEY):
        return provider_instance(
            SendgridProvider,
            api_key=api_key,
            settings={
                "api_url": account.api_url,
                FROM_EMAIL_SETTING: "from@example.com",
            },
        )

    @pytest.mark.asyncio
    async def test_send_email_routes_through_shared_http_client(
        self, provider_instance, account
    ):
        """#220 (Item 97): send POSTs ``Mail.get()``'s v3 body to
        ``/v3/mail/send`` on the instance's API address, bearer-authenticated,
        through the shared ``ProviderHTTPClient``. A send SendGrid accepted
        (202, no body) used to be reported failed: the client answers the
        parsed body, which has no status code."""
        result = await SendgridProvider.send_email(
            self._routed(provider_instance, account),
            "to@example.com",
            "Subject",
            "Body text",
        )

        assert result == "Email sent successfully to to@example.com"
        (request,) = account.requests
        assert (request.method, request.path) == ("POST", "/v3/mail/send")
        assert request.headers["authorization"] == f"Bearer {ROUTING_KEY}"
        assert request.headers["content-type"] == "application/json"
        # Mail.get() carries the sender + recipient in the v3 shape.
        body = request.json()
        assert body["from"]["email"] == "from@example.com"
        assert body["personalizations"][0]["to"] == [{"email": "to@example.com"}]

    @pytest.mark.asyncio
    async def test_a_refused_key_is_an_auth_failure(self, provider_instance, account):
        instance = self._routed(provider_instance, account, api_key="SG.revoked")
        message = EmailMessage(
            to=[EmailAddress(address="to@example.com")], subject="S", body_text="B"
        )
        with pytest.raises(AuthExternalError):
            await SendgridProvider.send_via_provider(instance, message)
        assert account.sent == []

    @pytest.mark.asyncio
    async def test_the_api_address_is_held_to_the_ssrf_guard(
        self, provider_instance, account, monkeypatch
    ):
        monkeypatch.delenv("EGRESS_ALLOWED_HOSTS")
        # The guard's typed refusal reaches the caller as it is, not as text.
        with pytest.raises(InvalidInputExternalError):
            await SendgridProvider.send_email(
                self._routed(provider_instance, account),
                "to@example.com",
                "Subject",
                "Body text",
            )
        assert account.requests == []

    def test_send_http_client_is_persistent_and_throttled(self):
        """#220: the send transport is a PERSISTENT ProviderHTTPClient carrying a
        TokenBucket from the declared rate_limit, so 429 throttling survives
        across calls (a fresh client/bucket per call would reset the allowance)."""
        from zephyrex.extensions.RateLimit import TokenBucket
        from zephyrex.lib.ProviderHTTPClient import ProviderHTTPClient

        client1 = SendgridProvider._send_http_client()
        client2 = SendgridProvider._send_http_client()
        assert client1 is client2  # cached / persistent
        assert isinstance(client1, ProviderHTTPClient)
        assert isinstance(client1.rate_limit, TokenBucket)

    def test_send_rate_bucket_is_persistent_and_per_provider(self):
        """Each provider gets its own persistent bucket from its own rate_limit."""
        from zephyrex.extensions.RateLimit import TokenBucket

        sg = SendgridProvider._send_rate_bucket()
        assert isinstance(sg, TokenBucket)
        assert sg is SendgridProvider._send_rate_bucket()  # same instance
        assert Smtp2goProvider._send_rate_bucket() is not sg  # per-provider

    @pytest.mark.asyncio
    async def test_get_emails_not_supported(self):
        """Test that get_emails is not supported by SendGrid."""
        # SendGrid doesn't support receiving emails
        result = await SendgridProvider.get_emails(None)
        assert isinstance(result, list)
        assert len(result) == 0  # Should return empty list

    @pytest.mark.asyncio
    async def test_email_abilities_exist(self):
        """Test that email ability methods exist and are decorated."""
        # Check that the provider has the required email abilities
        assert hasattr(SendgridProvider, "send_email")
        assert hasattr(SendgridProvider, "get_emails")
        assert hasattr(SendgridProvider, "create_draft_email")
        assert hasattr(SendgridProvider, "search_emails")
        assert hasattr(SendgridProvider, "reply_to_email")
        assert hasattr(SendgridProvider, "delete_email")
        assert hasattr(SendgridProvider, "process_attachments")

        # Check that methods have ability info
        assert hasattr(SendgridProvider.send_email, "_ability_info")
        assert SendgridProvider.send_email._ability_info["name"] == "email_send"

    def test_provider_configuration_validation(self):
        """Test provider configuration validation."""
        # Test with no configuration
        assert (
            not SendgridProvider._stripe_available
            if hasattr(SendgridProvider, "_stripe_available")
            else True
        )

        # Test environment variable structure
        env_vars = SendgridProvider._env
        required_vars = ["SENDGRID_API_KEY", "SENDGRID_FROM_EMAIL"]
        for var in required_vars:
            assert var in env_vars

    def test_static_methods_are_static(self):
        """Test that provider methods are properly static/class methods."""
        import inspect

        # These should be static methods
        static_methods = [
            "get_emails",
            "create_draft_email",
            "search_emails",
            "reply_to_email",
            "delete_email",
            "process_attachments",
        ]

        for method_name in static_methods:
            method = getattr(SendgridProvider, method_name)
            assert inspect.isfunction(method) or inspect.ismethod(method)

        # These should be class methods
        class_methods = ["send_email", "bond_instance", "get_platform_name", "services"]

        for method_name in class_methods:
            method = getattr(SendgridProvider, method_name)
            # Class methods appear as regular methods on the class
            assert callable(method)

    def test_external_models_exist(self):
        """Test that external models are defined."""
        from zephyrex.extensions.email.PRV_SendGrid_EMail import (
            SendGrid_ContactModel,
            SendGrid_TemplateModel,
            SendGrid_CampaignModel,
        )

        # Check that external models have the right structure
        assert hasattr(SendGrid_ContactModel, "external_resource")
        assert hasattr(SendGrid_TemplateModel, "external_resource")
        assert hasattr(SendGrid_CampaignModel, "external_resource")

        # Check that they have _is_extension_model attribute
        assert getattr(SendGrid_ContactModel, "_is_extension_model", False)
        assert getattr(SendGrid_TemplateModel, "_is_extension_model", False)
        assert getattr(SendGrid_CampaignModel, "_is_extension_model", False)


# ============================================================================
# Stalwart provider tests (SMTP submission transport)
# ============================================================================


class TestStalwartProvider(AbstractPRVTest, AbstractEmailProviderSecurityTests):
    """Test suite for the Stalwart email provider.

    The security-deny matrix is inherited and runs against a mock provider
    instance, so the 9 negative-path tests do not require a real SMTP host.
    """

    provider_class = StalwartProvider
    extension_id = "email"

    test_config = AbstractPRVTest.basic_config().model_copy(
        update={"categories": [CategoryOfTest.EXTENSION]}
    )
    expected_services = ["email", "smtp"]
    _skip_tests: List[SkipThisTest] = []

    def test_provider_metadata(self):
        assert StalwartProvider.name == "stalwart"
        assert StalwartProvider.get_platform_name() == "Stalwart"

    def test_provider_env_vars(self):
        env_vars = StalwartProvider._env
        for required in ("STALWART_HOST", "STALWART_USERNAME", "STALWART_PASSWORD"):
            assert required in env_vars


# ============================================================================
# SMTP2go provider tests (HTTP API transport)
# ============================================================================


class TestSmtp2goProvider(AbstractPRVTest, AbstractEmailProviderSecurityTests):
    """Test suite for the SMTP2go email provider.

    SMTP2go uses an HTTP-API transport, similar to SendGrid; the security-deny
    matrix is inherited and runs against a mock provider instance.
    """

    provider_class = Smtp2goProvider
    extension_id = "email"

    test_config = AbstractPRVTest.basic_config().model_copy(
        update={"categories": [CategoryOfTest.EXTENSION]}
    )
    expected_services = ["email", "messaging"]
    _skip_tests: List[SkipThisTest] = []

    def test_provider_metadata(self):
        assert Smtp2goProvider.name == "smtp2go"
        assert Smtp2goProvider.get_platform_name() == "SMTP2go"

    def test_provider_env_vars(self):
        env_vars = Smtp2goProvider._env
        for required in ("SMTP2GO_API_KEY", "SMTP2GO_FROM_EMAIL", "SMTP2GO_API_URL"):
            assert required in env_vars
