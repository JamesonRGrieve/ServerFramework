# SPDX-License-Identifier: AGPL-3.0-or-later
"""What a caller learns when every instance of a rotation fails: which
instances were tried, never what each failed with. That text can name an
internal host and port, an instance's name, a database error, or a secret
the instance's address carries; it goes to the log instead. The SSRF
guard's own refusals name only scheme, host and port."""

from __future__ import annotations

import json

import pytest
from fastapi import HTTPException

from zephyrex.extensions.ai.EXT_AI import EXT_AI
from zephyrex.extensions.ai.PRV_OpenAICompatible import PRV_OpenAICompatible_AI
from zephyrex.lib.ProviderHTTPClient import (
    SSRFGuardError,
    _where,
    validate_outbound_url,
)
from zephyrex.lib.Environment import env

HI = [{"role": "user", "content": "Hi"}]
SECRET = "sk-live-0123456789"
# Nothing listens on port 1: the connection is refused at once.
UNREACHABLE = "127.0.0.1:1"


async def test_an_exhausted_rotation_names_only_the_instances_tried(
    provider_instance, rotation_over, monkeypatch
):
    monkeypatch.setenv("EGRESS_ALLOWED_HOSTS", UNREACHABLE)
    instance = provider_instance(
        PRV_OpenAICompatible_AI,
        api_key=SECRET,
        model_name="m",
        settings={"base_url": f"http://{UNREACHABLE}/{SECRET}/v1"},
    )
    monkeypatch.setattr(EXT_AI, "_root_rotation_cache", rotation_over(instance))
    with pytest.raises(HTTPException) as raised:
        await EXT_AI.chat(HI, requester_id=env("SYSTEM_ID"))
    assert raised.value.status_code == 500
    body = json.dumps(raised.value.detail)
    for leaked in (SECRET, "127.0.0.1", instance.name, "Network error"):
        assert leaked not in body
    assert raised.value.detail["attempted_providers"] == [
        {"provider_instance_id": str(instance.id)}
    ]


@pytest.mark.parametrize(
    ("url", "where"),
    [
        (f"https://api.example/bot{SECRET}/send?key={SECRET}", "https://api.example"),
        (f"https://user:{SECRET}@api.example:8443/x", "https://api.example:8443"),
        ("http://[::1]:8080/x", "http://[::1]:8080"),
        ("not a url", "<url>"),
    ],
)
def test_where_names_scheme_host_and_port_only(url, where):
    assert _where(url) == where


@pytest.mark.parametrize(
    "url",
    [
        f"https://user:{SECRET}@api.example/x",
        f"gopher://api.example/{SECRET}",
        f"http://127.0.0.1/{SECRET}?key={SECRET}",
    ],
)
def test_the_guard_refuses_without_repeating_the_url(url, monkeypatch):
    monkeypatch.delenv("DISABLE_SSRF_GUARD", raising=False)
    monkeypatch.delenv("EGRESS_ALLOWED_HOSTS", raising=False)
    with pytest.raises(SSRFGuardError) as refused:
        validate_outbound_url(url)
    assert SECRET not in str(refused.value)
