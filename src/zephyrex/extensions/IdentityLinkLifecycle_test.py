# SPDX-License-Identifier: AGPL-3.0-or-later
"""Identity links follow their account: deleted with it, moved by a merge.

Before, only oauth_consumer's links did: a deleted account's certificate,
directory, RADIUS, Kerberos, SAML, forward- and proxy-auth links stayed live
(pointing at a deleted account), and a merge left them on the absorbed
account, so the survivor could not sign in with them."""

import importlib
import uuid
from types import SimpleNamespace
from typing import Any, List

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.IdentityLink import (
    IDENTITY_LINKS,
    IdentityLinkKind,
    erase_identity_links,
)
from zephyrex.extensions.proxy_auth_consumer.BLL_ProxyAuthConsumer import (
    UserProxyAuthLinkModel,
)
from zephyrex.extensions.proxy_auth_consumer.EXT_ProxyAuthConsumer import (
    EXT_ProxyAuthConsumer,
)
from zephyrex.lib.Environment import env
from zephyrex.logic.BLL_Auth import UserManager
from zephyrex.testing.factories import create_user

PROTOCOLS = {
    "x509_consumer": "BLL_X509Consumer",
    "forward_auth_consumer": "BLL_ForwardAuthConsumer",
    "saml_consumer": "BLL_SAMLConsumer",
    "radius_consumer": "BLL_RADIUSConsumer",
    "proxy_auth_consumer": "BLL_ProxyAuthConsumer",
    "ldap_consumer": "BLL_LDAPConsumer",
    "kerberos_consumer": "BLL_KerberosConsumer",
    "oauth_consumer": "BLL_OAuthConsumer",
}


def test_every_protocol_registers_its_links():
    for extension, module in PROTOCOLS.items():
        importlib.import_module(f"zephyrex.extensions.{extension}.{module}")
    assert set(PROTOCOLS) <= set(IDENTITY_LINKS)
    for extension in PROTOCOLS:
        kind = IDENTITY_LINKS[extension]
        assert kind.key, extension
        for column in kind.key + kind.secrets + ("user_id",):
            assert column in kind.model.model_fields, (extension, column)


class TestLinksFollowTheirAccount(ExtensionServerMixin):
    extension_class = EXT_ProxyAuthConsumer

    def _link(self, registry: Any, user_id: str, identity: str) -> Any:
        DB = UserProxyAuthLinkModel.DB(registry.DB.manager.Base)
        return DB.create(
            requester_id=env("ROOT_ID"),
            model_registry=registry,
            return_type="dto",
            override_dto=UserProxyAuthLinkModel,
            user_id=user_id,
            identity=identity,
        )

    def _identities(self, registry: Any, user_id: str) -> List[str]:
        kind = IDENTITY_LINKS["proxy_auth_consumer"]
        return sorted(link.identity for link in kind.links_of(registry, user_id))

    def test_a_deleted_account_takes_its_links(self, server):
        registry = server.app.state.model_registry
        owner, bystander = create_user(server), create_user(server)
        mine, theirs = f"mine-{uuid.uuid4().hex[:8]}", f"theirs-{uuid.uuid4().hex[:8]}"
        self._link(registry, owner.id, mine)
        self._link(registry, bystander.id, theirs)

        UserManager(requester_id=env("ROOT_ID"), model_registry=registry).delete(
            id=owner.id
        )

        assert self._identities(registry, owner.id) == []
        assert self._identities(registry, bystander.id) == [theirs]
        erase_identity_links(owner.id, registry)  # safe to run twice

    def test_a_merge_moves_links_and_drops_one_the_survivor_holds(self, server):
        registry = server.app.state.model_registry
        survivor, absorbed = create_user(server), create_user(server)
        shared = f"shared-{uuid.uuid4().hex[:8]}"
        moved = f"moved-{uuid.uuid4().hex[:8]}"
        self._link(registry, survivor.id, shared)
        self._link(registry, absorbed.id, shared)
        self._link(registry, absorbed.id, moved)

        IDENTITY_LINKS["proxy_auth_consumer"].merge(
            SimpleNamespace(
                model_registry=registry,
                initiating_user_id=survivor.id,
                target_user_id=absorbed.id,
            )
        )

        assert self._identities(registry, survivor.id) == sorted([shared, moved])
        assert self._identities(registry, absorbed.id) == []

    def test_one_extension_s_failure_does_not_keep_the_others_links(
        self, server, monkeypatch
    ):
        registry = server.app.state.model_registry
        owner = create_user(server)
        self._link(registry, owner.id, f"kept-{uuid.uuid4().hex[:8]}")

        class Broken(IdentityLinkKind):
            def erase(self, user_id: str, model_registry: Any) -> None:
                raise RuntimeError("this extension's table is gone")

        broken = Broken("broken_extension", UserProxyAuthLinkModel, ("identity",))
        # The broken extension's turn comes first.
        monkeypatch.setattr(
            "zephyrex.extensions.IdentityLink.IDENTITY_LINKS",
            {"aaa_broken": broken, **IDENTITY_LINKS},
        )

        erase_identity_links(owner.id, registry)
        assert self._identities(registry, owner.id) == []

    def test_an_extension_the_app_did_not_load_is_left_alone(self, server):
        registry = server.app.state.model_registry
        kind = IdentityLinkKind(
            "not_loaded_here", UserProxyAuthLinkModel, ("identity",)
        )
        assert not kind.loaded(registry)
        owner = create_user(server)
        identity = f"left-{uuid.uuid4().hex[:8]}"
        self._link(registry, owner.id, identity)
        kind.erase(owner.id, registry)
        assert self._identities(registry, owner.id) == [identity]
