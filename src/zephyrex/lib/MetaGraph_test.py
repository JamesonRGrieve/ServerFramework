# SPDX-License-Identifier: AGPL-3.0-or-later
"""Meta's Graph API helper: reading an error body's code, and a refused
token (Meta's 400 with code 190) typed as an auth failure, against a
stand-in and, with ZEPHYREX_TEST_LIVE=1, for real."""

from typing import ClassVar

import httpx
import pytest

from zephyrex.extensions.ExternalErrors import AuthExternalError
from zephyrex.lib.MetaGraph import FACEBOOK_GRAPH, graph_error_code, meta_graph
from zephyrex.lib.ProviderHTTPClient import ClientPolicy, ProviderHTTPClient
from zephyrex.testing.network import (  # noqa: F401 - stand_in is a fixture
    live,
    stand_in,
)


class GraphTestProvider:
    name: ClassVar[str] = "graph_test"

    @classmethod
    def http(cls) -> ProviderHTTPClient:
        return ProviderHTTPClient(
            policy=ClientPolicy(timeout=15), provider_name=cls.name
        )


@pytest.mark.parametrize(
    "payload, code",
    [
        ('{"error": {"code": 190, "type": "OAuthException"}}', 190),
        ('{"error": {"code": 100}}', 100),
        ('{"error": {}}', None),
        ("not json", None),
        (None, None),
    ],
)
def test_error_codes(payload, code):
    assert graph_error_code(payload) == code


def test_the_version_is_current():
    """v21.0 expires 2027-01-21; the helper must not pin an old version."""
    assert FACEBOOK_GRAPH.endswith("/v26.0")


async def test_a_refused_token_is_an_auth_failure(stand_in):
    stand_in.on(
        "graph.facebook.com",
        httpx.Response(
            400,
            json={
                "error": {
                    "message": "Invalid OAuth access token - Cannot parse access token",
                    "type": "OAuthException",
                    "code": 190,
                }
            },
        ),
    )
    with pytest.raises(AuthExternalError):
        await meta_graph(GraphTestProvider, "GET", "me", "not-a-real-token")
    assert stand_in.to("graph.facebook.com")


@live("https://graph.facebook.com")
async def test_a_refused_token_is_an_auth_failure_for_real():
    with pytest.raises(AuthExternalError):
        await meta_graph(GraphTestProvider, "GET", "me", "not-a-real-token")
