# SPDX-License-Identifier: AGPL-3.0-or-later
"""An attachment is its bytes (:class:`Attachment`), never a path on the
server: a send cannot be made to mail out a file the server holds, and a
typed message's attachments reach the provider as they were given."""

import base64
from typing import Any, Dict, List

import pytest

from zephyrex.extensions.AbstractExtensionProvider import (
    AbstractProviderInstance_SDK,
)
from zephyrex.extensions.email.EXT_EMail import (
    AbstractEmailProvider,
    Attachment,
    EmailAddress,
    EmailMessage,
)
from zephyrex.extensions.email.PRV_SMTP2Go_EMail import Smtp2goProvider

REPORT = Attachment(filename="report.pdf", content=b"%PDF-1.7 report")


class Answer:
    status_code = 200


class RecordingClient:
    def __init__(self) -> None:
        self.payloads: List[Dict[str, Any]] = []

    async def post(self, url: str, json: Dict[str, Any], **_: Any) -> Answer:
        self.payloads.append(json)
        return Answer()


@pytest.fixture
def smtp2go(monkeypatch) -> RecordingClient:
    client = RecordingClient()
    config = {
        "api_key": "key",
        "from_email": "a@example.org",
        "api_url": "https://api.smtp2go.example/v3",
    }
    monkeypatch.setattr(
        Smtp2goProvider,
        "bond_instance",
        classmethod(lambda cls, instance: AbstractProviderInstance_SDK(config)),
    )
    monkeypatch.setattr(
        Smtp2goProvider, "_send_http_client", classmethod(lambda cls: client)
    )
    return client


@pytest.mark.parametrize("path", ["/etc/passwd", "/srv/app/.env"])
def test_a_path_is_not_an_attachment(path):
    refused = AbstractEmailProvider._validate_send_inputs(
        "b@example.org", "Hi", "Hello", [path]
    )
    assert refused and "attachment" in refused


async def test_a_path_is_refused_before_anything_is_sent(smtp2go):
    paths: Any = ["/etc/passwd"]
    answer = await Smtp2goProvider.send_email(
        None, "b@example.org", "Hi", "Hello", attachments=paths
    )
    assert answer.startswith("Failed to send email")
    assert smtp2go.payloads == []


async def test_an_attachments_bytes_are_sent_under_its_name(smtp2go):
    answer = await Smtp2goProvider.send_email(
        None, "b@example.org", "Hi", "Hello", attachments=[REPORT]
    )
    assert answer == "Email sent successfully to b@example.org"
    ((sent,),) = [payload["attachments"] for payload in smtp2go.payloads]
    assert sent == {
        "filename": "report.pdf",
        "fileblob": base64.b64encode(REPORT.content).decode(),
        "mimetype": "application/pdf",
    }


async def test_a_typed_messages_attachments_reach_the_provider_as_given(smtp2go):
    message = EmailMessage(
        to=[EmailAddress(address="b@example.org")],
        subject="Hi",
        body_text="Hello",
        attachments=[REPORT],
    )
    await Smtp2goProvider.send(None, message)
    ((sent,),) = [payload["attachments"] for payload in smtp2go.payloads]
    assert sent["filename"] == "report.pdf"
    assert base64.b64decode(sent["fileblob"]) == REPORT.content
