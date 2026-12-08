# SPDX-License-Identifier: AGPL-3.0-or-later
"""Microsoft's and Mailgun's HTTP calls go through the provider's
``ProviderHTTPClient``, so the SSRF guard holds where they connect.

A user's ``api_url`` is checked when the instance bonds, but only for what
needs no lookup: a name is checked where it is connected to. Here a name
resolves to the server's own loopback, and a server there records anything
that reaches it; nothing may. Through an allowed host, the Graph search is
one quoted phrase however the query is written, and an upstream error is a
typed error that never carries the upstream body."""

import socket
from typing import Any, Iterator

import pytest

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.email.EXT_EMail import FROM_EMAIL_SETTING, EXT_EMail
from zephyrex.extensions.email.EmailTestSupport import email_instance
from zephyrex.extensions.email.MailAPITestServers import (
    LOOPBACK,
    Answer,
    LoopbackAPIServer,
    RecordedRequest,
)
from zephyrex.extensions.email.PRV_Mailgun_EMail import MailgunProvider
from zephyrex.extensions.email.PRV_Microsoft_EMail import MicrosoftProvider
from zephyrex.extensions.ExternalErrors import (
    InvalidInputExternalError,
    TransientExternalError,
)
from zephyrex.logic.BLL_Providers import ProviderInstanceModel

# A name the test resolves to the server's own loopback address.
REBOUND = "mail.example.test"
SENDER = {FROM_EMAIL_SETTING: "alice@example.org"}
UPSTREAM_SECRET = "internal-only-detail"


class Recorder(LoopbackAPIServer):
    """Answers every request 200 (an empty Graph list), or ``status`` with a
    body naming :data:`UPSTREAM_SECRET`."""

    def __init__(self, status: int = 200) -> None:
        super().__init__()
        self.status = status

    def answer(self, request: RecordedRequest) -> Answer:
        if self.status != 200:
            return self.status, {"error": UPSTREAM_SECRET}
        return 200, {"value": [], "id": "queued"}


class TestTheGuardHoldsWhereTheyConnect(ExtensionServerMixin):
    extension_class = EXT_EMail

    @pytest.fixture(autouse=True)
    def guarded(self, monkeypatch) -> None:
        monkeypatch.delenv("EGRESS_ALLOWED_HOSTS", raising=False)
        monkeypatch.delenv("DISABLE_SSRF_GUARD", raising=False)

    @pytest.fixture(autouse=True)
    def rebound(self, monkeypatch) -> None:
        real = socket.getaddrinfo

        def resolve(host: Any, port: Any, *args: Any, **kwargs: Any) -> Any:
            return real(LOOPBACK if host == REBOUND else host, port, *args, **kwargs)

        monkeypatch.setattr(socket, "getaddrinfo", resolve)

    @pytest.fixture
    def recorder(self) -> Iterator[Recorder]:
        with Recorder() as server:
            yield server

    def _user(
        self, model_registry: Any, owner: Any, provider: str, api_url: str
    ) -> ProviderInstanceModel:
        settings = {**SENDER, "api_url": api_url}
        if provider == "mailgun":
            settings["domain"] = "mg.example.org"
        return email_instance(
            model_registry,
            provider,
            settings,
            api_key="a-users-key",
            requester_id=owner.id,
            scope="user",
        )

    async def test_a_mailgun_send_to_a_name_on_the_servers_network_never_leaves(
        self, model_registry, admin_a, recorder
    ):
        user = self._user(
            model_registry, admin_a, "mailgun", f"http://{REBOUND}:{recorder.port}/v3"
        )
        with pytest.raises(InvalidInputExternalError):
            await MailgunProvider.send_email(user, "bob@example.org", "Hi", "Hello")
        assert recorder.requests == []

    async def test_a_microsoft_send_to_a_name_on_the_servers_network_never_leaves(
        self, model_registry, admin_a, recorder
    ):
        user = self._user(
            model_registry, admin_a, "microsoft", f"http://{REBOUND}:{recorder.port}"
        )
        with pytest.raises(InvalidInputExternalError):
            await MicrosoftProvider.send_email(user, "bob@example.org", "Hi", "Hello")
        assert recorder.requests == []

    async def test_a_microsoft_read_from_a_name_on_the_servers_network_never_leaves(
        self, model_registry, admin_a, recorder
    ):
        user = self._user(
            model_registry, admin_a, "microsoft", f"http://{REBOUND}:{recorder.port}"
        )
        assert await MicrosoftProvider.get_emails(user) == []
        assert await MicrosoftProvider.search_emails(user, "invoice") == []
        assert recorder.requests == []


class TestThroughAnAllowedHost(ExtensionServerMixin):
    extension_class = EXT_EMail

    def _instance(
        self, model_registry: Any, server: LoopbackAPIServer, provider: str
    ) -> ProviderInstanceModel:
        settings = {**SENDER, "api_url": server.base_url}
        if provider == "mailgun":
            settings.update(domain="mg.example.org", api_url=f"{server.base_url}/v3")
        return email_instance(model_registry, provider, settings, api_key="key-1")

    @pytest.fixture
    def allowed(self, monkeypatch) -> Any:
        def allow(server: LoopbackAPIServer) -> None:
            monkeypatch.setenv("EGRESS_ALLOWED_HOSTS", server.host)

        return allow

    async def test_a_graph_search_is_one_quoted_phrase(self, model_registry, allowed):
        from zephyrex.extensions.email.PRV_Microsoft_EMail import search_phrase

        query = 'invoice" OR from:"boss&$top=999'
        with Recorder() as server:
            allowed(server)
            instance = self._instance(model_registry, server, "microsoft")
            await MicrosoftProvider.search_emails(instance, query, max_emails=5)
        (sent,) = server.requests
        assert sent.path == "/me/messages"
        assert sent.query == {"$search": search_phrase(query), "$top": "5"}
        assert sent.headers["authorization"] == "Bearer key-1"

    def test_a_quote_or_backslash_cannot_end_the_phrase(self):
        from zephyrex.extensions.email.PRV_Microsoft_EMail import search_phrase

        assert search_phrase('a "b" c\\') == '"a \\"b\\" c\\\\"'

    async def test_a_folder_name_is_one_path_segment(self, model_registry, allowed):
        with Recorder() as server:
            allowed(server)
            instance = self._instance(model_registry, server, "microsoft")
            await MicrosoftProvider.get_emails(instance, folder_name="a/../b?x")
        (sent,) = server.requests
        assert sent.path == "/me/mailFolders/a/../b?x/messages"
        assert "x" not in sent.query

    async def test_mailgun_sends_with_its_basic_credentials(
        self, model_registry, allowed
    ):
        with Recorder() as server:
            allowed(server)
            instance = self._instance(model_registry, server, "mailgun")
            answer = await MailgunProvider.send_email(
                instance, "bob@example.org", "Hi", "Hello"
            )
        assert answer == "Email sent successfully to bob@example.org"
        (sent,) = server.requests
        assert sent.path == "/v3/mg.example.org/messages"
        assert sent.headers["authorization"] == "Basic YXBpOmtleS0x"

    @pytest.mark.parametrize("provider", ["mailgun", "microsoft"])
    async def test_an_upstream_error_never_carries_its_body(
        self, model_registry, allowed, provider
    ):
        send = {"mailgun": MailgunProvider, "microsoft": MicrosoftProvider}[provider]
        with Recorder(status=500) as server:
            allowed(server)
            instance = self._instance(model_registry, server, provider)
            with pytest.raises(TransientExternalError) as refused:
                await send.send_email(instance, "bob@example.org", "Hi", "Hello")
        assert UPSTREAM_SECRET not in str(refused.value)
