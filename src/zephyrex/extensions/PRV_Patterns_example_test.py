# SPDX-License-Identifier: AGPL-3.0-or-later
"""The example provider in PRV.Patterns.md ("Creating Providers", step 2)
is run from the page itself: what an author copies is a working provider
that meets the provider contract, not a sketch."""

import inspect
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest

from zephyrex.extensions.ExternalErrors import NotConfiguredExternalError
from zephyrex.extensions.messaging.EXT_Messaging import AbstractMessagingProvider
from zephyrex.logic.BLL_Providers import root_provider_status

PAGE = Path(__file__).with_name("PRV.Patterns.md")
EXAMPLE = re.compile(
    r"<!-- example: PRV_Chirp_Messaging -->\n```python\n(?P<code>.*?)```\n"
    r"<!-- /example -->",
    re.S,
)


def _example_source() -> str:
    found = EXAMPLE.search(PAGE.read_text())
    assert found, "PRV.Patterns.md has no PRV_Chirp_Messaging example"
    return found.group("code")


def _example_class() -> Any:
    namespace: Dict[str, Any] = {"__name__": "prv_patterns_example"}
    exec(compile(_example_source(), str(PAGE), "exec"), namespace)
    return namespace["PRV_Chirp_Messaging"]


Chirp = _example_class()


class StubInstance:
    """A user's provider instance without a database: a user's instance
    never falls back to the operator's environment."""

    scope = "user"

    def __init__(self, api_key: str = "") -> None:
        self.api_key = api_key

    def get_setting(self, key: str) -> Optional[str]:
        return None


class RecordingHTTP:
    """Stands in for ``http()``: records each request, answers ``reply``."""

    def __init__(self, reply: Any) -> None:
        self.reply = reply
        self.seen: List[Tuple[str, str, Dict[str, Any]]] = []

    async def request(self, method: str, url: str, **kwargs: Any) -> Any:
        self.seen.append((method, url, kwargs))
        return self.reply


def _recording(monkeypatch, reply: Any) -> RecordingHTTP:
    http = RecordingHTTP(reply)
    monkeypatch.setattr(Chirp, "http", classmethod(lambda cls: http))
    return http


BEARER = {"Authorization": "Bearer chirp-token"}


def test_the_example_is_short():
    """Settings plus endpoints: the class itself stays small."""
    body = _example_source().split("class PRV_Chirp_Messaging", 1)[1]
    assert len([line for line in body.splitlines() if line.strip()]) <= 50


def test_it_meets_the_provider_contract():
    assert issubclass(Chirp, AbstractMessagingProvider)
    assert not inspect.isabstract(Chirp)
    for method in ("bond_instance", "get_abilities", "_register_env_vars"):
        assert callable(getattr(Chirp, method))
    assert Chirp.get_abilities() == AbstractMessagingProvider.get_abilities()
    assert Chirp.bond_instance(StubInstance("chirp-token")) is not None


def test_its_settings_are_what_the_root_status_lists():
    (declared,) = Chirp.instance_settings
    assert (declared.key, declared.secret, declared.field) == (
        "api_key",
        True,
        "api_key",
    )
    status = root_provider_status({"messaging": [Chirp]})
    (entry,) = status.providers
    assert [setting.key for setting in entry.settings] == ["CHIRP_BOT_TOKEN"]
    assert entry.settings[0].secret is True


async def test_send_message(monkeypatch):
    http = _recording(monkeypatch, {"id": "m1"})
    sent = await Chirp.send_message(StubInstance("chirp-token"), "42", "hi")
    assert sent == {"message_id": "m1", "recipient": "42", "provider": "chirp"}
    assert http.seen == [
        (
            "POST",
            "https://api.chirp.example/v1/channels/42/messages",
            {"headers": BEARER, "json": {"text": "hi"}},
        )
    ]


async def test_get_message_history(monkeypatch):
    message = {"id": "m1", "author": "a", "text": "hi", "sent_at": "t"}
    http = _recording(monkeypatch, {"messages": [message]})
    found = await Chirp.get_message_history(StubInstance("chirp-token"), "42", 5)
    assert found == [{"id": "m1", "author": "a", "text": "hi", "timestamp": "t"}]
    assert http.seen[0][:2] == (
        "GET",
        "https://api.chirp.example/v1/channels/42/messages",
    )
    assert http.seen[0][2] == {"headers": BEARER, "params": {"limit": 5}}


async def test_delete_message(monkeypatch):
    http = _recording(monkeypatch, {})
    deleted = await Chirp.delete_message(StubInstance("chirp-token"), "42", "m1")
    assert deleted["deleted"] is True
    assert http.seen[0][:2] == (
        "DELETE",
        "https://api.chirp.example/v1/channels/42/messages/m1",
    )


async def test_an_instance_without_a_token_sends_nothing(monkeypatch):
    http = _recording(monkeypatch, {"id": "m1"})
    with pytest.raises(NotConfiguredExternalError, match="Chirp api_key"):
        await Chirp.send_message(StubInstance(), "42", "hi")
    assert http.seen == []
