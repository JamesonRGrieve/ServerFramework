# SPDX-License-Identifier: AGPL-3.0-or-later
"""The operator's provider instances: one rule, one lookup.

An instance is the operator's when it is root- or system-scoped, owned by no
user and no team, and created by ROOT or SYSTEM (``is_operator_instance``).
``operator_instances`` lists the live ones of the providers named, oldest
first, disabled ones included. ProviderInstanceManager refuses (422) to make
an operator-scoped instance that names a user or team, and the boot check
logs each operator-scoped instance that is not the operator's, and why."""

import uuid
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest
from fastapi import HTTPException

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.payment.EXT_Payment import EXT_Payment
from zephyrex.extensions.payment.PRV_Stripe_Payment import PRV_Stripe_Payment
from zephyrex.lib.Environment import env
from zephyrex.logic.BLL_Providers import (
    ProviderInstanceManager,
    ProviderInstanceModel,
    ProviderManager,
    is_operator_instance,
    operator_instance_failures,
    operator_instances,
    root_instance_name,
    warn_non_operator_instances,
)
from zephyrex.logic.RootAccess import root_update
from zephyrex.testing.factories import create_team, create_user

STRIPE = PRV_Stripe_Payment.name


def _row(**fields: Any) -> SimpleNamespace:
    base: Dict[str, Any] = {
        "scope": "root",
        "user_id": None,
        "team_id": None,
        "created_by_user_id": env("ROOT_ID"),
    }
    return SimpleNamespace(**{**base, **fields})


class TestTheRule:
    def test_root_or_system_scoped_unowned_and_server_made(self):
        assert is_operator_instance(_row())
        assert is_operator_instance(
            _row(scope="system", created_by_user_id=env("SYSTEM_ID"))
        )

    @pytest.mark.parametrize(
        "fields, reason",
        [
            ({"scope": "user"}, "scope is 'user'"),
            ({"user_id": "u-1"}, "names user u-1"),
            ({"team_id": "t-1"}, "names team t-1"),
            ({"created_by_user_id": "u-2"}, "created by u-2"),
        ],
    )
    def test_each_condition_is_named_when_it_fails(self, fields, reason):
        failures = operator_instance_failures(_row(**fields))
        assert len(failures) == 1 and failures[0].startswith(reason), failures
        assert not is_operator_instance(_row(**fields))


class TestOperatorInstances(ExtensionServerMixin):
    extension_class = EXT_Payment

    @staticmethod
    def _manager(model_registry: Any, requester_id: Optional[str] = None) -> Any:
        return ProviderInstanceManager(
            model_registry=model_registry,
            requester_id=requester_id or env("ROOT_ID"),
        )

    def _make(self, model_registry: Any, requester_id: Optional[str] = None, **fields):
        provider = ProviderManager.trusted(model_registry).get(name=STRIPE)
        return self._manager(model_registry, requester_id).create(
            provider_id=provider.id,
            name=f"Instance {uuid.uuid4().hex[:8]}",
            **fields,
        )

    @staticmethod
    def _ids(model_registry: Any, providers: Any = STRIPE) -> list:
        return [str(row.id) for row in operator_instances(model_registry, providers)]

    @staticmethod
    def _refused(call: Any, status: int) -> None:
        with pytest.raises(HTTPException) as refused:
            call()
        assert refused.value.status_code == status, refused.value.detail

    # The lookup

    def test_the_operators_are_listed_oldest_first_disabled_included(
        self, model_registry
    ):
        first = self._make(model_registry, scope="root")
        second = self._make(model_registry, scope="system", enabled=False)
        found = self._ids(model_registry)
        assert str(first.id) in found and str(second.id) in found
        assert found.index(str(first.id)) < found.index(str(second.id))
        assert self._ids(model_registry, [STRIPE]) == found

    def test_a_name_reads_only_the_instances_so_named(self, model_registry):
        """A lookup by name (a proxied upstream) reads that instance in SQL,
        not every operator instance to pick one: proxy auth read them all."""
        wanted = self._make(model_registry, scope="root")
        other = self._make(model_registry, scope="root")
        found = [
            str(row.id)
            for row in operator_instances(model_registry, STRIPE, wanted.name)
        ]
        assert found == [str(wanted.id)]
        assert str(other.id) in self._ids(model_registry)
        assert operator_instances(model_registry, STRIPE, "no such name") == []

    def test_the_seeded_root_instance_is_the_operators(self, model_registry):
        seeded = self._manager(model_registry).get(name=root_instance_name(STRIPE))
        assert str(seeded.id) in self._ids(model_registry)

    def test_a_users_instance_is_not(self, model_registry, server):
        user = create_user(server)
        mine = self._make(model_registry, requester_id=str(user.id), scope="user")
        made_for_them = self._make(model_registry, scope="user", user_id=str(user.id))
        found = self._ids(model_registry)
        assert str(mine.id) not in found and str(made_for_them.id) not in found

    def test_a_root_scoped_row_naming_a_user_or_team_is_not(
        self, model_registry, server
    ):
        """Rows the manager now refuses, as an older server could leave them."""
        user = create_user(server)
        team = create_team(server, str(user.id), name=f"T {uuid.uuid4().hex[:8]}")
        named_user = self._make(model_registry, scope="root")
        named_team = self._make(model_registry, scope="root")
        root_update(
            ProviderInstanceModel, model_registry, named_user.id, user_id=str(user.id)
        )
        root_update(
            ProviderInstanceModel, model_registry, named_team.id, team_id=str(team.id)
        )
        found = self._ids(model_registry)
        assert str(named_user.id) not in found
        assert str(named_team.id) not in found

    def test_no_provider_named_lists_nothing(self, model_registry):
        assert operator_instances(model_registry, []) == []
        assert operator_instances(model_registry, "no_such_provider") == []

    # The write rule

    def test_an_operator_scoped_create_names_no_user_or_team(
        self, model_registry, server
    ):
        user = create_user(server)
        team = create_team(server, str(user.id), name=f"T {uuid.uuid4().hex[:8]}")
        for scope in ("root", "system"):
            self._refused(
                lambda: self._make(model_registry, scope=scope, user_id=str(user.id)),
                422,
            )
            self._refused(
                lambda: self._make(model_registry, scope=scope, team_id=str(team.id)),
                422,
            )
            made = self._make(model_registry, scope=scope)
            assert made.user_id is None and made.team_id is None

    def test_an_update_cannot_make_an_owned_operator_row(self, model_registry, server):
        user = create_user(server)
        operators = self._make(model_registry, scope="root")
        self._refused(
            lambda: self._manager(model_registry).update(
                str(operators.id), user_id=str(user.id)
            ),
            422,
        )
        theirs = self._make(model_registry, scope="user", user_id=str(user.id))
        self._refused(
            lambda: self._manager(model_registry).update(str(theirs.id), scope="root"),
            422,
        )
        # Moving it and dropping its owner together makes it the operator's.
        moved = self._manager(model_registry).update(
            str(theirs.id), scope="root", user_id=None
        )
        assert moved.scope == "root" and moved.user_id is None

    # The boot check

    def test_the_boot_check_names_each_operator_scoped_row_that_is_not(
        self, model_registry, server, monkeypatch
    ):
        from zephyrex.logic import BLL_Providers

        lines: List[str] = []

        class Recorder:
            def warning(self, message: str, *args: Any) -> None:
                lines.append(message % args if args else message)

        # The log is loguru's: caplog sees it only where an earlier test set
        # up propagation, so the module's logger is read directly.
        monkeypatch.setattr(BLL_Providers, "logger", Recorder())
        user = create_user(server)
        clean = self._make(model_registry, scope="root")
        owned = self._make(model_registry, scope="root")
        root_update(
            ProviderInstanceModel, model_registry, owned.id, user_id=str(user.id)
        )
        warned = warn_non_operator_instances(model_registry)
        assert str(owned.id) in warned and str(clean.id) not in warned
        about = [line for line in lines if str(owned.id) in line]
        assert about and f"names user {user.id}" in about[0] and STRIPE in about[0]
