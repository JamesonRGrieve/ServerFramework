# SPDX-License-Identifier: AGPL-3.0-or-later
"""The client's address, as the per-address rate limits, lockouts and
proxy_auth see it, cannot be chosen by the client.

- From a peer that is not a trusted proxy, X-Forwarded-For is ignored.
- From a trusted proxy, the address is the nearest untrusted hop: a proxy
  that appends (nginx $proxy_add_x_forwarded_for) passes on whatever its
  client wrote to the left, so the leftmost entry is never believed.
- FORWARDED_ALLOW_IPS trusting every peer (uvicorn's own proxy headers) is
  named at startup: with it any client chooses the address the app sees.
"""

from types import SimpleNamespace
from typing import Iterator

import pytest

from zephyrex import warn_if_forwarding_trusts_everyone
from zephyrex.lib.InboundSecurity import (
    FORWARDED_ALLOW_IPS_DEFAULT,
    _parse_trusted_proxies,
    _resolve_actor_key,
    forwarded_allow_ips,
    forwarded_allow_ips_hazard,
    forwarded_allow_networks,
    resolve_client_ip,
)

PROXY = "10.0.0.5"


@pytest.fixture(autouse=True)
def trusted_proxy(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    _parse_trusted_proxies.cache_clear()
    monkeypatch.setenv("TRUSTED_PROXIES", "10.0.0.0/24")
    yield
    _parse_trusted_proxies.cache_clear()


class TestNearestUntrustedHop:
    def test_an_untrusted_peer_cannot_name_another_address(self) -> None:
        headers = {"X-Forwarded-For": "203.0.113.9"}
        assert resolve_client_ip(headers, peer_host="198.51.100.7") == "198.51.100.7"

    def test_a_client_written_hop_left_of_the_proxys_is_ignored(self) -> None:
        # The client sent "X-Forwarded-For: 203.0.113.9"; the proxy appended
        # the address it saw.
        headers = {"X-Forwarded-For": "203.0.113.9, 198.51.100.7"}
        assert resolve_client_ip(headers, peer_host=PROXY) == "198.51.100.7"

    def test_a_chain_of_trusted_proxies_is_walked(self) -> None:
        headers = {"X-Forwarded-For": "203.0.113.9, 198.51.100.7, 10.0.0.8"}
        assert resolve_client_ip(headers, peer_host=PROXY) == "198.51.100.7"

    def test_a_malformed_hop_ends_the_walk(self) -> None:
        headers = {"X-Forwarded-For": "198.51.100.7, not-an-address, 10.0.0.8"}
        assert resolve_client_ip(headers, peer_host=PROXY) == "10.0.0.8"

    def test_every_hop_trusted_leaves_the_leftmost(self) -> None:
        headers = {"X-Forwarded-For": "10.0.0.7, 10.0.0.8"}
        assert resolve_client_ip(headers, peer_host=PROXY) == "10.0.0.7"

    def test_the_rate_limit_key_cannot_be_rotated_through_a_proxy(self) -> None:
        """Ten requests with ten different client-written addresses, all
        through the trusted proxy from one client: one key."""
        keys = {
            _resolve_actor_key(
                "ip",
                SimpleNamespace(
                    client=SimpleNamespace(host=PROXY),
                    headers={"X-Forwarded-For": f"203.0.113.{n}, 198.51.100.7"},
                ),
            )
            for n in range(10)
        }
        assert len(keys) == 1


class TestForwardedAllowIps:
    def test_uvicorns_default_applies_when_unset(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("FORWARDED_ALLOW_IPS", raising=False)
        assert forwarded_allow_ips() == FORWARDED_ALLOW_IPS_DEFAULT
        assert forwarded_allow_ips("10.0.0.5") == "10.0.0.5"

    @pytest.mark.parametrize("raw", ["*", "10.0.0.5,*", "0.0.0.0/0", "::/0"])
    def test_trusting_every_peer_is_a_hazard(self, raw: str) -> None:
        assert forwarded_allow_networks(raw)[0] is True
        hazard = forwarded_allow_ips_hazard(raw)
        assert hazard and "rate limits" in hazard

    @pytest.mark.parametrize("raw", ["127.0.0.1", "10.0.0.0/24, ::1", ""])
    def test_named_proxies_are_no_hazard(self, raw: str) -> None:
        assert forwarded_allow_ips_hazard(raw) is None

    def test_startup_warns_and_still_starts(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("FORWARDED_ALLOW_IPS", "*")
        assert warn_if_forwarding_trusts_everyone(True) is not None
        assert warn_if_forwarding_trusts_everyone(True, ["10.0.0.5"]) is None
        assert warn_if_forwarding_trusts_everyone(False) is None
