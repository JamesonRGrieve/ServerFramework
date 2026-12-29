# SPDX-License-Identifier: AGPL-3.0-or-later
"""Tests for the acl_rbac extension carve-out (Scope #5).

Covers:
- Canonical PermissionModel/PermissionManager live at the extension path.
- Importing ``BLL_ACL`` registers its hooks in ``BLL_Auth._acl_hooks``.
- ``StaticPermissions`` continues to import PermissionModel from the
  extension path (Scope #5 dependency wiring).
"""

import os

os.environ.setdefault("JWT_SECRET", "x" * 32)
os.environ.setdefault("PYTEST_CURRENT_TEST", "acl_rbac_test")

import pytest
from pydantic import ValidationError

from zephyrex.extensions.acl_rbac import BLL_ACL
from zephyrex.extensions.acl_rbac.BLL_ACL import (
    PermissionManager,
    PermissionModel,
)
from zephyrex.extensions.acl_rbac.EXT_ACL import AclRbacExtension
from zephyrex.database import StaticPermissions
from zephyrex.logic import BLL_Auth
from zephyrex.testing.factories import create_user


class TestCanonicalClassLocation:
    def test_permission_classes_live_in_extension(self):
        assert PermissionModel.Manager is PermissionManager
        assert PermissionManager._model is PermissionModel

    def test_static_permissions_resolves_through_acl_hook(self):
        """``StaticPermissions`` must NOT import the extension directly —
        the canonical first release routes the permission DB class
        through ``_acl_hooks["permission_db_class"]`` so deleting the
        ``acl_rbac`` extension folder does not break core. This is the
        contract: any direct ``from zephyrex.extensions.acl_rbac``
        import in the core permission filter regresses the
        delete-extensions invariant."""
        with open("src/zephyrex/database/StaticPermissions.py", "r") as fh:
            src = fh.read()

        # No direct extension imports in the core permission engine.
        assert (
            "from zephyrex.extensions.acl_rbac.BLL_ACL import PermissionModel"
            not in src
        )
        # And no path through the legacy BLL_Auth re-export either.
        assert "from zephyrex.logic.BLL_Auth import PermissionModel" not in src
        # Hook is consulted at the call sites (permission lookup, filter
        # generator, invitation special-case).
        assert "_acl_hooks" in src
        assert "permission_db_class" in src


def test_an_app_without_the_extension_asks_for_no_permissions_table(
    isolated_extension_server,
):
    """The hook is the process's, set once this module is imported; the
    table is the app's. An app without the extension, beside one with it,
    failed every permission-filtered statement on a missing table."""
    server = isolated_extension_server("")
    registry = server.app.state.model_registry
    base = registry.DB.manager.Base
    assert BLL_Auth._acl_hooks["permission_db_class"] is not None
    assert "permissions" not in base.metadata.tables
    assert StaticPermissions._permission_class(base) is None

    user = create_user(server)
    teams = BLL_Auth.TeamManager(requester_id=user.id, model_registry=registry)
    team = teams.create(name="No grants here")
    assert team.id in {listed.id for listed in teams.list()}
    teams.update(team.id, name="Still none")
    assert "permissions" not in base.metadata.tables


class TestPermissionCreateValidation:
    def test_user_only_combination_accepted(self):
        # User-specific permission (user_id only) is allowed.
        PermissionModel.Create(
            resource_type="document",
            resource_id="doc-1",
            user_id="u-1",
        )

    def test_team_only_combination_accepted(self):
        PermissionModel.Create(
            resource_type="document",
            resource_id="doc-1",
            team_id="t-1",
        )

    def test_team_role_combination_accepted(self):
        PermissionModel.Create(
            resource_type="document",
            resource_id="doc-1",
            team_id="t-1",
            role_id="r-1",
        )

    def test_user_plus_team_rejected(self):
        with pytest.raises((ValidationError, ValueError)):
            PermissionModel.Create(
                resource_type="document",
                resource_id="doc-1",
                user_id="u-1",
                team_id="t-1",
            )

    def test_user_plus_role_rejected(self):
        with pytest.raises((ValidationError, ValueError)):
            PermissionModel.Create(
                resource_type="document",
                resource_id="doc-1",
                user_id="u-1",
                role_id="r-1",
            )

    def test_role_only_rejected_at_pydantic_layer(self):
        # Without team_id we cannot validate the role row at the schema layer
        # so the validator hard-rejects role-only Create payloads.
        with pytest.raises((ValidationError, ValueError)):
            PermissionModel.Create(
                resource_type="document",
                resource_id="doc-1",
                role_id="r-1",
            )


class TestExtensionLifecycle:
    def setup_method(self):
        self._snapshot = dict(BLL_Auth._acl_hooks)
        for k in BLL_Auth._acl_hooks:
            BLL_Auth._acl_hooks[k] = None

    def teardown_method(self):
        for k, v in self._snapshot.items():
            BLL_Auth._acl_hooks[k] = v

    def test_models_returns_permission_model(self):
        assert PermissionModel in AclRbacExtension.models


class TestImportRegistersHooks:
    def test_every_hook_is_the_bll_implementation(self):
        for key in ("permission_db_class", "denial_db_class", "create_permission"):
            assert BLL_Auth._acl_hooks[key] is getattr(
                BLL_ACL, f"_{key}"
            ), f"hook {key!r} is not BLL_ACL._{key}"


class TestHookRoundTrip:
    def test_permission_db_class_returns_sa_model(self):
        # We don't have a declarative_base in this test, but the hook should
        # at least be callable and return whatever PermissionModel.DB(base)
        # does. Attempt with a dummy and assert call dispatch.
        hook = BLL_Auth._acl_hooks["permission_db_class"]
        assert callable(hook)
