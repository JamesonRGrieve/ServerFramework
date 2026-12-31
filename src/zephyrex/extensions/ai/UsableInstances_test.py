# SPDX-License-Identifier: AGPL-3.0-or-later
"""usable_instance and usable_instances: one rule for "a provider instance
this user may use now", tested once for every caller.

Real instances of the AI extension's OpenAI-compatible provider, real
permission grants; nothing is called upstream."""

import uuid
from typing import Any, List

import pytest
from fastapi import HTTPException

from zephyrex.extensions.acl_rbac.BLL_ACL import PermissionManager
from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.ai.EXT_AI import CHAT, EXT_AI
from zephyrex.extensions.ExternalErrors import InvalidInputExternalError
from zephyrex.lib.Environment import env
from zephyrex.lib.QueryBudget import collect_reports, query_scope
from zephyrex.logic.BLL_Providers import (
    ProviderInstanceManager,
    ProviderInstanceModel,
    ProviderManager,
)
from zephyrex.testing.QueryProbes import ProbeWork

PROVIDER = "openai_compatible"


def helpers() -> Any:
    """The module under test, imported when a test runs (it is new)."""
    from zephyrex.extensions.ai import UsableInstances

    return UsableInstances


def instance_of(model_registry: Any, owner_id: str) -> Any:
    provider = ProviderManager(
        requester_id=env("ROOT_ID"), model_registry=model_registry
    ).get(name=PROVIDER)
    return ProviderInstanceManager(
        requester_id=owner_id, model_registry=model_registry
    ).create(
        name=f"model {uuid.uuid4().hex}",
        provider_id=provider.id,
        model_name="test-model",
    )


def grant(model_registry: Any, instance_id: str, user_id: str, **levels: bool) -> None:
    table = ProviderInstanceModel.DB(model_registry.DB.manager.Base).__tablename__
    PermissionManager(
        model_registry=model_registry, requester_id=env("ROOT_ID")
    ).create(resource_type=table, resource_id=instance_id, user_id=user_id, **levels)


class TestUsableInstance(ExtensionServerMixin):
    extension_class = EXT_AI

    def test_the_owners_live_instance_is_usable(self, admin_a, model_registry):
        instance = instance_of(model_registry, admin_a.id)
        provider, live = helpers().usable_instance(
            model_registry, admin_a.id, instance.id, capability=CHAT, spend=True
        )
        assert provider.name == PROVIDER
        assert live.id == instance.id

    def test_another_users_instance_is_not_found(
        self, admin_a, admin_b, model_registry
    ):
        instance = instance_of(model_registry, admin_a.id)
        with pytest.raises(HTTPException) as refused:
            helpers().usable_instance(model_registry, admin_b.id, instance.id)
        assert refused.value.status_code == 404

    @pytest.mark.parametrize("reader", ["owner", "root"])
    def test_a_deleted_instance_is_not_found_even_to_root(
        self, admin_a, model_registry, reader
    ):
        instance = instance_of(model_registry, admin_a.id)
        ProviderInstanceManager(
            requester_id=admin_a.id, model_registry=model_registry
        ).delete(instance.id)
        requester = admin_a.id if reader == "owner" else env("ROOT_ID")
        with pytest.raises(HTTPException) as refused:
            helpers().usable_instance(model_registry, requester, instance.id)
        assert refused.value.status_code == 404

    def test_seeing_is_not_spending(self, admin_a, admin_b, model_registry):
        instance = instance_of(model_registry, admin_a.id)
        grant(model_registry, instance.id, admin_b.id, can_view=True)
        provider, _ = helpers().usable_instance(model_registry, admin_b.id, instance.id)
        assert provider.name == PROVIDER
        with pytest.raises(HTTPException) as refused:
            helpers().usable_instance(
                model_registry, admin_b.id, instance.id, spend=True
            )
        assert refused.value.status_code == 403
        assert refused.value.detail == "Not authorized to use this account"

    def test_use_lets_a_user_spend(self, admin_a, admin_b, model_registry):
        instance = instance_of(model_registry, admin_a.id)
        grant(model_registry, instance.id, admin_b.id, can_view=True, can_execute=True)
        _, live = helpers().usable_instance(
            model_registry, admin_b.id, instance.id, spend=True
        )
        assert live.id == instance.id

    def test_a_disabled_instance_says_so(self, admin_a, model_registry):
        instance = instance_of(model_registry, admin_a.id)
        ProviderInstanceManager(
            requester_id=admin_a.id, model_registry=model_registry
        ).update(instance.id, enabled=False)
        with pytest.raises(InvalidInputExternalError, match="This account is disabled"):
            helpers().usable_instance(model_registry, admin_a.id, instance.id)

    def test_an_instance_without_the_capability_is_refused(
        self, admin_a, model_registry
    ):
        instance = instance_of(model_registry, admin_a.id)
        with pytest.raises(
            InvalidInputExternalError, match=f"{instance.id} is not a nothing account"
        ):
            helpers().usable_instance(
                model_registry, admin_a.id, instance.id, capability="nothing"
            )

    def test_an_instance_of_another_providers_set_is_refused(
        self, admin_a, model_registry
    ):
        instance = instance_of(model_registry, admin_a.id)
        with pytest.raises(InvalidInputExternalError, match="is not a usable account"):
            helpers().usable_instance(
                model_registry, admin_a.id, instance.id, providers=[]
            )

    def test_the_plural_keeps_order_and_drops_the_unusable(
        self, admin_a, admin_b, model_registry
    ):
        first = instance_of(model_registry, admin_a.id)
        theirs = instance_of(model_registry, admin_b.id)
        off = instance_of(model_registry, admin_a.id)
        gone = instance_of(model_registry, admin_a.id)
        last = instance_of(model_registry, admin_a.id)
        mine = ProviderInstanceManager(
            requester_id=admin_a.id, model_registry=model_registry
        )
        mine.update(off.id, enabled=False)
        mine.delete(gone.id)
        usable = helpers().usable_instances(
            model_registry,
            admin_a.id,
            [last.id, theirs.id, off.id, gone.id, first.id],
            capability=CHAT,
        )
        assert [live.id for _, live in usable] == [last.id, first.id]

    @pytest.mark.parametrize("reader", ["owner", "root"])
    def test_the_plural_never_returns_a_deleted_one(
        self, admin_a, model_registry, reader
    ):
        gone = instance_of(model_registry, admin_a.id)
        ProviderInstanceManager(
            requester_id=admin_a.id, model_registry=model_registry
        ).delete(gone.id)
        requester = admin_a.id if reader == "owner" else env("ROOT_ID")
        assert helpers().usable_instances(model_registry, requester, [gone.id]) == []

    def test_the_plural_spends_only_where_the_user_may(
        self, admin_a, admin_b, model_registry
    ):
        seen, used = (instance_of(model_registry, admin_a.id) for _ in range(2))
        grant(model_registry, seen.id, admin_b.id, can_view=True)
        grant(model_registry, used.id, admin_b.id, can_view=True, can_execute=True)
        ids = [seen.id, used.id]
        for spend, expected in ((False, ids), (True, [used.id])):
            usable = helpers().usable_instances(
                model_registry, admin_b.id, ids, spend=spend
            )
            assert [live.id for _, live in usable] == expected

    def test_the_plural_reads_no_more_for_more_instances(self, admin_a, model_registry):
        """It read each instance three times over, one after another."""
        ids = [instance_of(model_registry, admin_a.id).id for _ in range(5)]

        def statements(asked: List[str]) -> int:
            with collect_reports() as reports, query_scope("usable", mode="log"):
                usable = helpers().usable_instances(model_registry, admin_a.id, asked)
            assert [live.id for _, live in usable] == asked
            return ProbeWork.of(reports).statements

        statements(ids)
        assert 0 < statements(ids) <= statements(ids[:1])
