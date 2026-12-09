# SPDX-License-Identifier: AGPL-3.0-or-later
"""How the operator's instances are written: the seeded ``Root_<Provider>``
ones, and those ROOT or SYSTEM create in an operator scope through
ProviderInstanceManager. An operator's instance is root- or system-scoped,
owned by no user or team, and created by ROOT or SYSTEM; these pin that the
paths that make one write it so."""

import uuid
from typing import Any

import pytest

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.payment.EXT_Payment import EXT_Payment
from zephyrex.extensions.payment.PRV_Stripe_Payment import PRV_Stripe_Payment
from zephyrex.lib.Environment import env
from zephyrex.logic.AbstractLogicManager.ownership import server_side
from zephyrex.logic.BLL_Providers import (
    ProviderInstanceManager,
    ProviderInstanceModel,
    ProviderManager,
    root_instance_name,
)


def _owners(row: Any) -> str:
    return (
        f"scope={row.scope!r} user_id={row.user_id!r} team_id={row.team_id!r} "
        f"created_by={row.created_by_user_id!r}"
    )


def _is_operators(row: Any) -> bool:
    return (
        row.scope in ("root", "system")
        and row.user_id is None
        and row.team_id is None
        and server_side(str(row.created_by_user_id))
    )


class TestOperatorInstancesAreWrittenUnowned(ExtensionServerMixin):
    extension_class = EXT_Payment

    @staticmethod
    def _manager(model_registry: Any, requester: str) -> ProviderInstanceManager:
        return ProviderInstanceManager(
            model_registry=model_registry, requester_id=env(requester)
        )

    def test_the_seeded_root_instance(self, model_registry):
        row = ProviderInstanceModel.model_validate(
            self._manager(model_registry, "ROOT_ID").get(
                name=root_instance_name(PRV_Stripe_Payment.name)
            ),
            from_attributes=True,
        )
        assert _is_operators(row), _owners(row)

    @pytest.mark.parametrize("requester", ["ROOT_ID", "SYSTEM_ID"])
    @pytest.mark.parametrize("scope", ["root", "system"])
    def test_one_the_operator_creates_naming_no_owner(
        self, model_registry, requester, scope
    ):
        provider = ProviderManager.trusted(model_registry).get(
            name=PRV_Stripe_Payment.name
        )
        made = self._manager(model_registry, requester).create(
            provider_id=provider.id,
            name=f"Operator {uuid.uuid4().hex[:8]}",
            scope=scope,
        )
        row = ProviderInstanceModel.model_validate(made, from_attributes=True)
        assert _is_operators(row), _owners(row)
