# SPDX-License-Identifier: AGPL-3.0-or-later
"""IdentityLink's ``operator_instances`` is the framework's one rule.

The identity-vouching extensions (forward-auth, Kerberos, the proxy-auth
provider) ask IdentityLink which instances of their provider the operator
holds. It answers with ``BLL_Providers.operator_instances``: root- or
system-scoped, owned by no user or team, created by ROOT or SYSTEM, live,
oldest first, disabled ones included. A provider name nobody registered
has no instances, so nothing vouches."""

import uuid
from typing import Any, List

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.IdentityLink import operator_instances
from zephyrex.extensions.payment.EXT_Payment import EXT_Payment
from zephyrex.extensions.payment.PRV_Stripe_Payment import PRV_Stripe_Payment
from zephyrex.lib.Environment import env
from zephyrex.logic.BLL_Providers import (
    ProviderInstanceManager,
    ProviderInstanceModel,
    ProviderManager,
)
from zephyrex.logic.BLL_Providers import operator_instances as the_rule
from zephyrex.logic.RootAccess import root_update

STRIPE = PRV_Stripe_Payment.name


class TestIdentityLinkOperatorInstances(ExtensionServerMixin):
    extension_class = EXT_Payment

    @staticmethod
    def _make(model_registry: Any, **fields: Any) -> Any:
        provider = ProviderManager.trusted(model_registry).get(name=STRIPE)
        return ProviderInstanceManager(
            model_registry=model_registry, requester_id=env("ROOT_ID")
        ).create(
            provider_id=provider.id,
            name=f"Instance {uuid.uuid4().hex[:8]}",
            **fields,
        )

    @staticmethod
    def _ids(model_registry: Any) -> List[str]:
        return [str(row.id) for row in operator_instances(model_registry, STRIPE)]

    def test_it_answers_as_the_framework_rule_does(self, model_registry):
        first = self._make(model_registry, scope="root")
        second = self._make(model_registry, scope="system", enabled=False)
        found = self._ids(model_registry)
        assert found.index(str(first.id)) < found.index(str(second.id))
        assert found == [str(row.id) for row in the_rule(model_registry, STRIPE)]

    def test_an_unscoped_server_made_row_does_not_vouch(self, model_registry):
        """A user-scoped row ROOT made and nobody owns, as an older server
        could leave it: not the operator's, so it vouches for nobody."""
        row = self._make(model_registry, scope="root")
        root_update(ProviderInstanceModel, model_registry, row.id, scope="user")
        assert str(row.id) not in self._ids(model_registry)

    def test_a_provider_nobody_registered_has_no_instances(self, model_registry):
        name = f"no_such_provider_{uuid.uuid4().hex[:8]}"
        assert operator_instances(model_registry, name) == []
