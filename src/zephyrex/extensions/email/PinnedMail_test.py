# SPDX-License-Identifier: AGPL-3.0-or-later
"""A user's or team's mail connections go only to checked addresses.

The name ``mail.test`` answers each lookup from a script: the old code
checked one answer at bond and connected with the next, so a name that
answers a harmless address first and loopback after reached the server's
own network. Here ``127.0.0.2`` stands for the harmless address (taken off
the blocked list, nothing listening), ``127.0.0.1`` for the private one (a
listener counting every connection it is offered)."""

from __future__ import annotations

import ipaddress
import socket
import ssl
import threading
import time
from typing import Any, Dict, Iterator, List

import pytest

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.email.EmailTestSupport import email_instance
from zephyrex.extensions.ExternalErrors import BaseExternalError
from zephyrex.extensions.email.EXT_EMail import EXT_EMail
from zephyrex.extensions.email.PinnedMail import (
    PinnedIMAP4_SSL,
    PinnedPOP3_SSL,
    PinnedSMTP,
    imap_class,
    pop3_class,
    smtp_class,
    smtp_target,
)
from zephyrex.extensions.email.PRV_IMAP_EMail import IMAPProvider
from zephyrex.lib import ProviderHTTPClient as guard

HARMLESS = "127.0.0.2"


class Listener:
    """A loopback TCP server that greets like SMTP and counts connections."""

    def __init__(self) -> None:
        self.server = socket.create_server(("127.0.0.1", 0))
        self.port = self.server.getsockname()[1]
        self.accepted = 0
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        while True:
            try:
                connection, _ = self.server.accept()
            except OSError:
                return
            self.accepted += 1
            try:
                connection.sendall(b"220 test ESMTP\r\n")
            finally:
                connection.close()

    def seen(self, at_least: int = 1, timeout: float = 2.0) -> int:
        """The connections accepted, once ``at_least`` are or ``timeout``
        passes: a client's connect completes in the kernel before this
        thread's accept() returns, so the count lags it."""
        deadline = time.monotonic() + timeout
        while self.accepted < at_least and time.monotonic() < deadline:
            time.sleep(0.01)
        return self.accepted

    def close(self) -> None:
        self.server.close()


@pytest.fixture
def listener() -> Iterator[Listener]:
    served = Listener()
    yield served
    served.close()


def without(networks: Any, removed: str) -> tuple:
    """``networks`` with ``removed`` cut out of whichever holds it."""
    cut = ipaddress.ip_network(removed)
    kept: List[Any] = []
    for net in networks:
        if net.subnet_of(cut):  # A piece of an earlier cut, inside this one.
            continue
        kept.extend(net.address_exclude(cut) if cut.subnet_of(net) else [net])
    return tuple(kept)


@pytest.fixture(autouse=True)
def guarded(monkeypatch) -> None:
    monkeypatch.delenv("EGRESS_ALLOWED_HOSTS", raising=False)
    monkeypatch.delenv("DISABLE_SSRF_GUARD", raising=False)
    monkeypatch.setattr(
        guard,
        "_BLOCKED_V4_NETWORKS",
        without(guard._BLOCKED_V4_NETWORKS, f"{HARMLESS}/32"),
    )


def resolving(monkeypatch, answers: Dict[str, List[str]]) -> Dict[str, int]:
    """Each name answers its script in turn (the last repeating); the
    lookups each name received are counted."""
    real = socket.getaddrinfo
    lookups: Dict[str, int] = {}

    def lookup(host: Any, port: Any, *a: Any, **k: Any) -> Any:
        if host not in answers:
            return real(host, port, *a, **k)
        count = lookups.get(host, 0)
        lookups[host] = count + 1
        address = answers[host][min(count, len(answers[host]) - 1)]
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, int(port)))]

    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    return lookups


def allow_loopback(monkeypatch) -> None:
    monkeypatch.setattr(
        guard,
        "_BLOCKED_V4_NETWORKS",
        without(guard._BLOCKED_V4_NETWORKS, "127.0.0.0/8"),
    )


class TestAUsersMailServer(ExtensionServerMixin):
    extension_class = EXT_EMail

    async def test_a_rebinding_smtp_host_never_reaches_loopback(
        self, model_registry, admin_a, listener, monkeypatch
    ):
        resolving(
            monkeypatch,
            {"imap.test": [HARMLESS], "mail.test": [HARMLESS, "127.0.0.1"]},
        )
        user = email_instance(
            model_registry,
            "imap",
            {
                "imap_host": "imap.test",
                "smtp_host": "mail.test",
                "smtp_port": str(listener.port),
                "username": "alice@example.org",
                "password": "alice-password",
            },
            requester_id=admin_a.id,
            scope="user",
        )
        with pytest.raises(BaseExternalError):
            await IMAPProvider.send_email(user, "bob@example.org", "Hi", "Hi")
        assert listener.seen(timeout=0.3) == 0


def test_a_name_answering_loopback_is_refused_at_connect(listener, monkeypatch):
    resolving(monkeypatch, {"private.test": ["127.0.0.1"]})
    with pytest.raises(guard.SSRFGuardError):
        PinnedSMTP("private.test", listener.port, timeout=5)
    assert listener.seen(timeout=0.3) == 0


def test_a_checked_name_is_connected_at_its_checked_address(listener, monkeypatch):
    allow_loopback(monkeypatch)
    lookups = resolving(monkeypatch, {"pinned.test": ["127.0.0.1"]})
    with PinnedSMTP() as smtp:
        code, _ = smtp.connect("pinned.test", listener.port)
    assert code == 220
    assert listener.seen() == 1 and lookups == {"pinned.test": 1}


async def test_aiosmtplib_gets_a_pinned_socket_and_keeps_the_host(
    listener, monkeypatch
):
    allow_loopback(monkeypatch)
    resolving(monkeypatch, {"pinned.test": ["127.0.0.1"]})
    target = await smtp_target("pinned.test", listener.port, guarded=True)
    try:
        assert target["hostname"] == "pinned.test" and "port" not in target
        assert target["sock"].getpeername() == ("127.0.0.1", listener.port)
    finally:
        target["sock"].close()
    assert await smtp_target("mail.test", 25, guarded=False) == {
        "hostname": "mail.test",
        "port": 25,
    }


class Handshake(Exception):
    pass


class RecordingContext(ssl.SSLContext):
    """Records the name a TLS handshake would verify, then stops."""

    seen: List[Any] = []

    def wrap_socket(self, sock: Any, *a: Any, server_hostname: Any = None, **k: Any):
        RecordingContext.seen.append(server_hostname)
        sock.close()
        raise Handshake()


@pytest.mark.parametrize("kind", ["imap", "pop3"])
def test_tls_names_the_host_on_a_pinned_socket(kind, listener, monkeypatch):
    allow_loopback(monkeypatch)
    resolving(monkeypatch, {"tls.test": ["127.0.0.1"]})
    RecordingContext.seen = []
    context = RecordingContext(ssl.PROTOCOL_TLS_CLIENT)
    with pytest.raises(Handshake):
        if kind == "imap":
            PinnedIMAP4_SSL("tls.test", listener.port, ssl_context=context)
        else:
            PinnedPOP3_SSL("tls.test", listener.port, context=context)
    assert RecordingContext.seen == ["tls.test"]
    assert listener.seen() == 1


def test_only_a_guarded_instance_gets_the_pinned_clients():
    import imaplib
    import poplib
    import smtplib

    assert smtp_class(False) is smtplib.SMTP and smtp_class(True) is PinnedSMTP
    assert imap_class(False, True) is imaplib.IMAP4_SSL
    assert imap_class(True, True) is PinnedIMAP4_SSL
    assert pop3_class(False, False) is poplib.POP3
    assert pop3_class(True, True) is PinnedPOP3_SSL
