# SPDX-License-Identifier: AGPL-3.0-or-later
"""The mailbox providers whose libraries block (``imaplib``, ``poplib``,
Google's API client) read on a worker thread, never on the event loop, so
one slow mail server cannot stall every other request the server holds.

An IMAP folder is one quoted string and a search's text is a literal, so
neither can add to the command: a folder holding a line break is refused
before any connection is made."""

import threading
from typing import Any, Dict, List, Optional, Tuple

import pytest

from zephyrex.extensions.AbstractExtensionProvider import (
    AbstractProviderInstance_SDK,
)
from zephyrex.extensions.email import PRV_Google_EMail, PRV_POP3_EMail
from zephyrex.extensions.email.PRV_Google_EMail import GoogleProvider
from zephyrex.extensions.email.PRV_IMAP_EMail import IMAPProvider
from zephyrex.extensions.email.PRV_POP3_EMail import POP3Provider

MESSAGE = b"From: a@example.org\r\nTo: b@example.org\r\nSubject: Hi\r\n\r\nHello\r\n"
CONFIG: Dict[str, Any] = {
    "imap_host": "mail.example.org",
    "imap_port": 993,
    "username": "user",
    "password": "pass",
    "use_ssl": True,
}


def bonded(monkeypatch, provider: Any) -> None:
    def bond(cls: Any, instance: Any) -> AbstractProviderInstance_SDK:
        return AbstractProviderInstance_SDK(dict(CONFIG, access_token="t"))

    monkeypatch.setattr(provider, "bond_instance", classmethod(bond))


class FakeIMAP:
    """An IMAP connection that records the thread it is used on and what
    it is sent."""

    def __init__(self) -> None:
        self.threads: List[threading.Thread] = []
        self.sent: List[Tuple[Any, ...]] = []
        self.literal: Optional[bytes] = None
        self.literals: List[Optional[bytes]] = []

    def select(self, mailbox: str) -> Tuple[str, List[bytes]]:
        self.threads.append(threading.current_thread())
        self.sent.append(("SELECT", mailbox))
        return "OK", [b"1"]

    def search(self, charset: Any, *criteria: str) -> Tuple[str, List[bytes]]:
        self.sent.append(("SEARCH", charset, *criteria))
        self.literals.append(self.literal)
        self.literal = None
        return "OK", [b"1"]

    def fetch(self, msg_id: bytes, parts: str) -> Tuple[str, List[Any]]:
        return "OK", [(b"1 (RFC822 {%d}" % len(MESSAGE), MESSAGE)]

    def logout(self) -> None:
        pass


@pytest.fixture
def imap(monkeypatch) -> FakeIMAP:
    fake = FakeIMAP()
    connections: List[Dict[str, Any]] = []

    def connect(cls: Any, cfg: Dict[str, Any]) -> FakeIMAP:
        connections.append(cfg)
        return fake

    monkeypatch.setattr(IMAPProvider, "_imap_connect", classmethod(connect))
    bonded(monkeypatch, IMAPProvider)
    return fake


class TestIMAP:
    async def test_a_read_runs_off_the_event_loop(self, imap):
        loop_thread = threading.current_thread()
        (summary,) = await IMAPProvider.get_emails(None, max_emails=1)
        assert summary["subject"] == "Hi"
        assert imap.threads and loop_thread not in imap.threads

    async def test_a_search_runs_off_the_event_loop(self, imap):
        loop_thread = threading.current_thread()
        await IMAPProvider.search_emails(None, "invoice")
        assert imap.threads and loop_thread not in imap.threads

    async def test_the_search_text_is_a_literal(self, imap):
        query = 'x" OR ALL "'
        await IMAPProvider.search_emails(None, query)
        assert imap.sent[-1] == ("SEARCH", "UTF-8", "TEXT")
        assert imap.literals[-1] == query.encode()

    async def test_a_folder_is_one_quoted_string(self, imap):
        await IMAPProvider.get_emails(None, folder_name='Sent "Items"\\x')
        assert imap.sent[0] == ("SELECT", '"Sent \\"Items\\"\\\\x"')

    @pytest.mark.parametrize("folder", ["INBOX\r\nA1 DELETE INBOX", "IN\x00BOX"])
    async def test_a_folder_that_would_end_the_command_is_refused(self, imap, folder):
        assert await IMAPProvider.get_emails(None, folder_name=folder) == []
        assert imap.sent == []


class TestPOP3:
    async def test_a_read_runs_off_the_event_loop(self, monkeypatch):
        threads: List[threading.Thread] = []

        class FakePOP3:
            def __init__(self, host: str, port: int) -> None:
                threads.append(threading.current_thread())

            def user(self, name: str) -> None:
                pass

            def pass_(self, password: str) -> None:
                pass

            def list(self) -> Tuple[bytes, List[bytes]]:
                return b"+OK", [b"1 10"]

            def retr(self, number: int) -> Tuple[bytes, List[bytes], int]:
                return b"+OK", MESSAGE.split(b"\r\n"), len(MESSAGE)

            def quit(self) -> None:
                pass

        monkeypatch.setattr(PRV_POP3_EMail, "pop3_class", lambda *_: FakePOP3)
        bonded(monkeypatch, POP3Provider)
        loop_thread = threading.current_thread()
        (summary,) = await POP3Provider.get_emails(None, max_emails=1)
        assert summary["subject"] == "Hi"
        assert threads and loop_thread not in threads


class TestGmail:
    @pytest.fixture
    def service_threads(self, monkeypatch) -> List[threading.Thread]:
        threads: List[threading.Thread] = []

        class Call:
            def __init__(self, answer: Dict[str, Any]) -> None:
                self.answer = answer

            def execute(self) -> Dict[str, Any]:
                threads.append(threading.current_thread())
                return self.answer

        class Messages:
            def list(self, **_: Any) -> Call:
                return Call({"messages": [{"id": "m1"}]})

            def get(self, **_: Any) -> Call:
                headers = [{"name": "Subject", "value": "Hi"}]
                return Call({"payload": {"headers": headers}, "snippet": "s"})

            def send(self, **_: Any) -> Call:
                return Call({"id": "m2"})

        class Users:
            def messages(self) -> Messages:
                return Messages()

        class Service:
            def users(self) -> Users:
                return Users()

        monkeypatch.setattr(PRV_Google_EMail, "_google_available", lambda: True)
        monkeypatch.setattr(
            GoogleProvider, "_build_service", classmethod(lambda cls, token: Service())
        )
        bonded(monkeypatch, GoogleProvider)
        return threads

    async def test_a_read_runs_off_the_event_loop(self, service_threads):
        loop_thread = threading.current_thread()
        (summary,) = await GoogleProvider.get_emails(None)
        assert summary["subject"] == "Hi"
        (found,) = await GoogleProvider.search_emails(None, "invoice")
        assert found["subject"] == "Hi"
        assert service_threads and loop_thread not in service_threads

    async def test_a_send_runs_off_the_event_loop(self, service_threads):
        loop_thread = threading.current_thread()
        answer = await GoogleProvider.send_email(None, "b@example.org", "Hi", "Hello")
        assert answer == "Email sent successfully to b@example.org"
        assert service_threads and loop_thread not in service_threads
