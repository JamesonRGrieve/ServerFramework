# SPDX-License-Identifier: AGPL-3.0-or-later
"""Sign in as the user a trusted, authenticating reverse proxy asserts.

``POST /v1/auth/proxy/login`` reads the identity an upstream proxy that has
already authenticated the user puts in a request header, maps it to a local
user through a link made on first sign-in, and issues the same session as
password login. Users list and remove their links at ``/v1/auth/proxy``.
See ``BLL_ProxyAuthConsumer`` for the trust and mapping rules.

- ``PROXY_AUTH_CONSUMER_TRUSTED_PROXIES``: comma-separated addresses or
  CIDRs of the proxies whose headers are believed (as the app sees the
  peer). Empty: no header is ever believed.

"As the app sees the peer" is after uvicorn's proxy headers: for a peer in
``FORWARDED_ALLOW_IPS`` (uvicorn's default ``127.0.0.1``), uvicorn replaces
the peer with the nearest untrusted ``X-Forwarded-For`` hop, which that
peer's client may have written. Each address ``FORWARDED_ALLOW_IPS``
trusts must therefore be a trusted proxy here too, or a client sending
through it could name a trusted proxy as itself; ``validate_config``
reports any that is not.
- ``PROXY_AUTH_CONSUMER_USER_HEADER``: the header naming the user. Default
  ``X-Forwarded-User``.
- ``PROXY_AUTH_CONSUMER_NAME_HEADER``: a new account's display name.
  Default ``X-Forwarded-Name``.
- ``PROXY_AUTH_CONSUMER_EMAIL_HEADER``: the user's email. Default
  ``X-Forwarded-Email``. Read only when
- ``PROXY_AUTH_CONSUMER_TRUST_EMAIL`` is true: the proxy has verified the
  emails it asserts, so one may sign in to the account that has it.

The complementary ``proxy_auth_provider`` extension implements the other
side (this server setting proxy headers for downstream services).
"""

from typing import Any, ClassVar, Dict, List, Optional, Sequence, Set

from zephyrex.extensions.AbstractExtensionProvider import (
    AbstractStaticExtension,
    ability,
)
from zephyrex.lib.Dependencies import Dependencies, EXT_Dependency
from zephyrex.lib.InboundSecurity import (
    _parse_trusted_proxies,
    forwarded_allow_ips,
    forwarded_allow_networks,
)
from zephyrex.lib.Environment import env
from zephyrex.lib.OffLoop import off_loop


def forwarding_wider_than(trusted: Sequence[Any], allow_ips: str) -> Optional[str]:
    """Why ``allow_ips`` (uvicorn's FORWARDED_ALLOW_IPS) lets a client pose
    as one of the ``trusted`` proxies, or None: it believes X-Forwarded-For
    from every peer, or from a peer that is not itself a trusted proxy."""
    wildcard, networks = forwarded_allow_networks(allow_ips)
    wider = [
        str(network)
        for network in networks
        if not any(
            network.version == proxy.version and network.subnet_of(proxy)
            for proxy in trusted
        )
    ]
    if not wildcard and not wider:
        return None
    named = "every peer" if wildcard else ", ".join(wider)
    return (
        f"FORWARDED_ALLOW_IPS={allow_ips!r} believes X-Forwarded-For from "
        f"{named}, beyond PROXY_AUTH_CONSUMER_TRUSTED_PROXIES: a client sending "
        "through it can name a trusted proxy as itself and sign in as anyone. "
        "Set FORWARDED_ALLOW_IPS to trusted proxies only (or run without "
        "proxy headers)"
    )


class EXT_ProxyAuthConsumer(AbstractStaticExtension):
    name: ClassVar[str] = "proxy_auth_consumer"
    version: ClassVar[str] = "2.0.0"
    description: ClassVar[str] = (
        "Sign in as the user a trusted, authenticating reverse proxy asserts "
        "in a request header (X-Forwarded-User, Remote-User)."
    )

    _env: ClassVar[Dict[str, Any]] = {
        "PROXY_AUTH_CONSUMER_TRUSTED_PROXIES": "",
        "PROXY_AUTH_CONSUMER_USER_HEADER": "X-Forwarded-User",
        "PROXY_AUTH_CONSUMER_NAME_HEADER": "X-Forwarded-Name",
        "PROXY_AUTH_CONSUMER_EMAIL_HEADER": "X-Forwarded-Email",
        "PROXY_AUTH_CONSUMER_TRUST_EMAIL": "false",
    }

    dependencies: ClassVar[Dependencies] = Dependencies(
        [
            EXT_Dependency(
                name="auth_session",
                friendly_name="Sessions",
                optional=True,
                reason="Persists the sessions sign-in issues, so they can be revoked",
            ),
            EXT_Dependency(
                name="auth_invitations",
                friendly_name="Invitations",
                optional=True,
                reason="REGISTRATION_MODE=invite admits a new user by invitation",
            ),
        ]
    )

    _abilities: ClassVar[Set[str]] = {"proxy_auth_linked_identities"}

    @classmethod
    def validate_config(cls) -> List[str]:
        raw = (env("PROXY_AUTH_CONSUMER_TRUSTED_PROXIES") or "").strip()
        if not raw:
            return [
                "PROXY_AUTH_CONSUMER_TRUSTED_PROXIES is unset; "
                "proxy sign-in is refused from every address"
            ]
        try:
            trusted = _parse_trusted_proxies(raw)
        except ValueError as exc:
            return [f"PROXY_AUTH_CONSUMER_TRUSTED_PROXIES: {exc}"]
        problem = forwarding_wider_than(trusted, forwarded_allow_ips())
        return [problem] if problem else []

    @classmethod
    @ability("proxy_auth_linked_identities")
    @off_loop
    def proxy_auth_linked_identities(cls, requester_id: str) -> List[Dict[str, Any]]:
        """The proxy identities that sign in as ``requester_id``."""
        from zephyrex.extensions.proxy_auth_consumer.BLL_ProxyAuthConsumer import (
            UserProxyAuthLinkManager,
        )

        manager = cls.as_requester(UserProxyAuthLinkManager, requester_id)
        return [
            {
                "id": str(link.id),
                "identity": link.identity,
                "last_login_at": link.last_login_at,
            }
            for link in manager.list(user_id=requester_id) or []
        ]
