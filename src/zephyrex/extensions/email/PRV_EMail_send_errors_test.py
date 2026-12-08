# SPDX-License-Identifier: AGPL-3.0-or-later
"""A failed send answers with the kind of failure, never a server's or a
library's own text (which can carry an upstream body, an address on the
server's network or a credential); the reason is in the log. A typed
external error reaches the caller as it is."""

from typing import Any

import pytest

from zephyrex.extensions.AbstractExtensionProvider import (
    AbstractProviderInstance_SDK,
)
from zephyrex.extensions.email.PRV_SMTP2Go_EMail import Smtp2goProvider
from zephyrex.extensions.ExternalErrors import (
    AuthExternalError,
    TransientExternalError,
)

DETAIL = "upstream said: key sk-live-123 is not valid for 10.0.0.5"


class FailingClient:
    def __init__(self, failure: Exception) -> None:
        self.failure = failure

    async def post(self, *_: Any, **__: Any) -> Any:
        raise self.failure


@pytest.fixture
def failing(monkeypatch) -> Any:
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

    def fail_with(failure: Exception) -> None:
        client = FailingClient(failure)
        monkeypatch.setattr(
            Smtp2goProvider, "_send_http_client", classmethod(lambda cls: client)
        )

    return fail_with


async def test_a_failure_raises_its_kind_not_its_text(failing):
    """Transient, so the rotation moves on; named by its kind, never the
    library's text."""
    failing(RuntimeError(DETAIL))
    with pytest.raises(TransientExternalError) as raised:
        await Smtp2goProvider.send_email(None, "b@example.org", "Hi", "Hello")
    assert str(raised.value.message) == "Failed to send email: RuntimeError"
    assert DETAIL not in str(raised.value)


async def test_a_typed_error_reaches_the_caller(failing):
    failing(AuthExternalError("refused", provider="smtp2go"))
    with pytest.raises(AuthExternalError):
        await Smtp2goProvider.send_email(None, "b@example.org", "Hi", "Hello")
