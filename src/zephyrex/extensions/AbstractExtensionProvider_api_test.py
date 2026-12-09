# SPDX-License-Identifier: AGPL-3.0-or-later
"""The base provider's shared call path: ``required``, ``token``,
``auth_headers``, ``api``, the access-token cache behind
``request_headers`` and the default ``bond_instance``, and how rotation
treats an account that is not configured."""

import logging
import uuid
from typing import Any, ClassVar, Dict, List, Optional, Tuple
from unittest.mock import MagicMock

import pytest

import zephyrex.extensions.AbstractExtensionProvider as provider_module
from zephyrex.extensions.AbstractExtensionProvider import (
    AbstractProviderInstance,
    AbstractStaticProvider,
    InstanceSetting,
)
from zephyrex.extensions.ExternalErrors import (
    AuthExternalError,
    InvalidInputExternalError,
    NotConfiguredExternalError,
    RotationPolicy,
)
from zephyrex.lib.Dependencies import Dependencies
from zephyrex.lib.TokenCache import fingerprint
from zephyrex.logic.BLL_Providers import reset_auth_cooldowns, reset_sticky_sessions
from zephyrex.logic.RotationTestDoubles import fake_rotation_manager


class StubInstance:
    """A provider instance without a database: its ``api_key`` column and
    its setting rows."""

    def __init__(self, api_key: str = "", **settings: str) -> None:
        self.id = str(uuid.uuid4())
        self.api_key = api_key
        self.settings = settings

    def get_setting(self, key: str) -> Optional[str]:
        return self.settings.get(key)


class ApiProvider(AbstractStaticProvider):
    name: ClassVar[str] = "api_stub"
    friendly_name: ClassVar[str] = "API Stub"
    extension_type: ClassVar[str] = "test"
    description: ClassVar[str] = "A provider that talks to its upstream per call"
    _env: ClassVar[Dict[str, Any]] = {}
    dependencies: ClassVar[Dependencies] = Dependencies([])
    api_url: ClassVar[str] = "https://api.example.org/v1"
    instance_settings: ClassVar[Tuple[InstanceSetting, ...]] = (
        InstanceSetting.api_key("Stub API key"),
        InstanceSetting("region", "Stub region"),
    )


class BotProvider(ApiProvider):
    name: ClassVar[str] = "bot_stub"
    auth_scheme: ClassVar[str] = "Bot"


class RecordingHTTP:
    """Stands in for ``http()``: records each request, answers ``{}``."""

    def __init__(self) -> None:
        self.seen: List[Tuple[str, str, Dict[str, Any]]] = []

    async def request(self, method: str, url: str, **kwargs: Any) -> Any:
        self.seen.append((method, url, kwargs))
        return {}


@pytest.fixture
def recorded(monkeypatch) -> RecordingHTTP:
    http = RecordingHTTP()
    monkeypatch.setattr(ApiProvider, "http", classmethod(lambda cls: http))
    return http


class TestInstanceSettingApiKey:
    def test_the_factory_declares_a_secret_api_key_column(self):
        declared = InstanceSetting.api_key("Key", env="STUB_API_KEY")
        assert declared == InstanceSetting(
            "api_key", "Key", env="STUB_API_KEY", secret=True, field="api_key"
        )


class TestRequired:
    def test_a_set_value_is_returned_stripped(self):
        assert ApiProvider.required(StubInstance(region=" eu "), "region") == "eu"

    @pytest.mark.parametrize("value", ["", "   "])
    def test_a_missing_value_is_not_configured(self, value):
        with pytest.raises(NotConfiguredExternalError) as raised:
            ApiProvider.required(StubInstance(region=value), "region")
        assert raised.value.message == "API Stub region not configured"
        assert raised.value.provider == "api_stub"
        assert raised.value.provider == "api_stub"

    def test_not_configured_is_an_auth_error(self):
        # Rotation treats it as a credential problem: advance, no retries.
        assert issubclass(NotConfiguredExternalError, AuthExternalError)

    def test_token_is_the_api_key(self):
        assert ApiProvider.token(StubInstance(api_key="k1")) == "k1"
        with pytest.raises(NotConfiguredExternalError, match="api_key"):
            ApiProvider.token(StubInstance())


class TestApi:
    def test_auth_headers_carry_the_scheme_and_key(self):
        instance = StubInstance(api_key="k1")
        assert ApiProvider.auth_headers(instance) == {"Authorization": "Bearer k1"}
        assert BotProvider.auth_headers(instance) == {"Authorization": "Bot k1"}

    async def test_a_relative_path_joins_the_api_url(self, recorded):
        await ApiProvider.api(
            StubInstance(api_key="k1"), "GET", "/items", params={"q": "x"}
        )
        assert recorded.seen == [
            (
                "GET",
                "https://api.example.org/v1/items",
                {"headers": {"Authorization": "Bearer k1"}, "params": {"q": "x"}},
            )
        ]

    async def test_a_full_url_is_used_as_given(self, recorded):
        await ApiProvider.api(
            StubInstance(api_key="k1"), "POST", "https://upload.example.org/x"
        )
        assert recorded.seen[0][1] == "https://upload.example.org/x"

    async def test_the_callers_headers_add_to_and_override_auth(self, recorded):
        await ApiProvider.api(
            StubInstance(api_key="k1"),
            "GET",
            "/items",
            headers={"Accept": "application/json", "Authorization": "Basic x"},
        )
        assert recorded.seen[0][2]["headers"] == {
            "Authorization": "Basic x",
            "Accept": "application/json",
        }

    async def test_no_key_sends_nothing(self, recorded):
        with pytest.raises(NotConfiguredExternalError):
            await ApiProvider.api(StubInstance(), "GET", "/items")
        assert recorded.seen == []


class TestDefaultBond:
    def test_the_instance_itself_is_bonded(self):
        instance = StubInstance(api_key="k1")
        bonded = ApiProvider.bond_instance(instance)
        assert isinstance(bonded, AbstractProviderInstance)


class TestRotation:
    @pytest.fixture(autouse=True)
    def _fresh_rotation_state(self):
        reset_auth_cooldowns()
        reset_sticky_sessions()
        yield
        reset_auth_cooldowns()
        reset_sticky_sessions()

    def test_an_unconfigured_account_is_skipped_without_retries(self, monkeypatch):
        """An unconfigured first account and a configured second: the call
        succeeds on the second, and the first is tried once, though its
        policy would retry a transient failure."""
        retrying = type(
            "P",
            (),
            {
                "rotation_policy": RotationPolicy(
                    transient_max_retries=3,
                    transient_base_ms=1,
                    transient_max_ms=1,
                    transient_jitter=0.0,
                )
            },
        )
        unconfigured = MagicMock()
        unconfigured.name = "unconfigured"
        unconfigured.provider_class = retrying
        configured = MagicMock()
        configured.name = "configured"
        configured.provider_class = retrying
        stubs: Dict[str, Any] = {
            "unconfigured": StubInstance(),
            "configured": StubInstance(api_key="k2"),
        }
        rm = fake_rotation_manager(monkeypatch, [unconfigured, configured])
        tried: List[str] = []

        def call(instance: Any) -> str:
            tried.append(instance.name)
            return ApiProvider.token(stubs[instance.name])

        assert rm.rotate(call) == "k2"
        assert tried == ["unconfigured", "configured"]


class OAuthProvider(ApiProvider):
    """Trades its key for a short-lived token, as eBay, Walmart, Etsy,
    Amazon and PayPal do."""

    name: ClassVar[str] = "oauth_stub"
    friendly_name: ClassVar[str] = "OAuth Stub"
    exchanges: ClassVar[List[str]] = []
    refuse_exchange: ClassVar[bool] = False

    @classmethod
    async def request_headers(cls, instance: Any) -> Dict[str, str]:
        key = cls.token(instance)

        async def fetch() -> Tuple[str, float]:
            if cls.refuse_exchange:
                raise InvalidInputExternalError(
                    "400 from the token endpoint", upstream_status=400
                )
            cls.exchanges.append(key)
            return f"access-{len(cls.exchanges)}", 3600.0

        return {
            "Authorization": f"Bearer {await cls.access_token(instance, fetch, key)}"
        }


class RefusingHTTP(RecordingHTTP):
    """Refuses the credential of each call while ``refuse`` is set."""

    refuse = False

    async def request(self, method: str, url: str, **kwargs: Any) -> Any:
        self.seen.append((method, url, kwargs))
        if self.refuse:
            raise AuthExternalError("401", upstream_status=401)
        return {}


class TestAccessToken:
    @pytest.fixture
    def http(self, monkeypatch) -> RefusingHTTP:
        http = RefusingHTTP()
        monkeypatch.setattr(OAuthProvider, "http", classmethod(lambda cls: http))
        monkeypatch.setattr(OAuthProvider, "exchanges", [])
        monkeypatch.setattr(OAuthProvider, "refuse_exchange", False)
        return http

    @staticmethod
    def instance() -> StubInstance:
        return StubInstance(api_key="k1")

    async def test_a_token_is_exchanged_once_and_reused(self, http):
        instance = self.instance()
        await OAuthProvider.api(instance, "GET", "/a")
        await OAuthProvider.api(instance, "GET", "/b")
        assert OAuthProvider.exchanges == ["k1"]
        assert [kwargs["headers"] for _, _, kwargs in http.seen] == [
            {"Authorization": "Bearer access-1"}
        ] * 2

    async def test_a_refused_call_drops_the_token(self, http):
        instance = self.instance()
        await OAuthProvider.api(instance, "GET", "/a")
        http.refuse = True
        with pytest.raises(AuthExternalError):
            await OAuthProvider.api(instance, "GET", "/a")
        http.refuse = False
        await OAuthProvider.api(instance, "GET", "/a")
        assert OAuthProvider.exchanges == ["k1", "k1"]
        assert http.seen[-1][2]["headers"] == {"Authorization": "Bearer access-2"}

    async def test_a_refused_exchange_is_refused_credentials(self, http):
        OAuthProvider.refuse_exchange = True
        with pytest.raises(AuthExternalError, match="OAuth Stub refused") as raised:
            await OAuthProvider.api(self.instance(), "GET", "/a")
        assert raised.value.upstream_status == 400
        assert http.seen == []

    async def test_the_cache_holds_a_digest_of_the_credentials_never_them(self, http):
        """The cache's key names the provider and the instance; what it
        keeps of the credentials is their sha256 fingerprint."""
        secret = f"sk-live-{uuid.uuid4().hex}"
        instance = StubInstance(api_key=secret)
        await OAuthProvider.api(instance, "GET", "/a")
        key = OAuthProvider.token_key(instance)
        held, token, _ = provider_module._ACCESS_TOKENS._tokens[key]
        assert held == fingerprint(secret)
        assert token == "access-1"
        assert all(
            secret not in cached_key and secret not in credentials
            for cached_key, (credentials, _t, _e) in (
                provider_module._ACCESS_TOKENS._tokens.items()
            )
        )

    async def test_no_error_or_log_line_carries_a_credential_or_token(
        self, http, monkeypatch, caplog
    ):
        """An upstream answer that echoes the credential, a refused
        exchange and a refused call: neither the secret nor an access token
        reaches an error's text or a log line."""
        secret = f"sk-live-{uuid.uuid4().hex}"
        instance = StubInstance(api_key=secret)
        caplog.set_level(logging.DEBUG)
        await OAuthProvider.api(instance, "GET", "/a")
        http.refuse = True
        with pytest.raises(AuthExternalError) as refused_call:
            await OAuthProvider.api(instance, "GET", "/a")
        http.refuse = False

        async def echoing_refusal() -> Tuple[str, float]:
            raise InvalidInputExternalError(
                "400", upstream_status=400, upstream_payload=f"bad client {secret}"
            )

        with pytest.raises(AuthExternalError) as refused_exchange:
            await OAuthProvider.access_token(instance, echoing_refusal, secret)
        for raised in (refused_call.value, refused_exchange.value):
            assert secret not in str(raised) and "access-1" not in str(raised)
        assert all(
            secret not in record.getMessage() and "access-1" not in record.getMessage()
            for record in caplog.records
        )
