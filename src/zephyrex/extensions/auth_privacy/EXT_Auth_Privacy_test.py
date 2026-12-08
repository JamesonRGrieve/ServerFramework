# SPDX-License-Identifier: AGPL-3.0-or-later
"""Tests for the auth_privacy data-residency extension."""

import os

os.environ.setdefault("JWT_SECRET", "x" * 32)
os.environ.setdefault("PYTEST_CURRENT_TEST", "auth_privacy_test")

import pytest
from fastapi import HTTPException

from zephyrex.extensions.auth_privacy.BLL_Auth_Privacy import (
    DataRegionManager,
    DataRegionModel,
    DataResidencyPreferenceManager,
    DataResidencyPreferenceModel,
)
from zephyrex.extensions.auth_privacy.EXT_Auth_Privacy import (
    EXT_Auth_Privacy,
)
from zephyrex.testing.fixtures import CORE_COMPANION_EXTENSIONS


class TestCanonicalWiring:
    def test_data_region_manager_round_trip(self):
        assert DataRegionModel.Manager is DataRegionManager
        assert DataRegionManager._model is DataRegionModel

    def test_data_residency_manager_round_trip(self):
        assert DataResidencyPreferenceModel.Manager is DataResidencyPreferenceManager
        assert DataResidencyPreferenceManager._model is DataResidencyPreferenceModel

    def test_extension_metadata(self):
        assert EXT_Auth_Privacy.name == "auth_privacy"
        abilities = EXT_Auth_Privacy.get_abilities()
        assert "data_residency_register_region" in abilities
        assert "data_residency_pin_tenant" in abilities


class TestUserXorTeamValidation:
    def test_neither_set_rejected(self):
        with pytest.raises(HTTPException) as exc_info:
            DataResidencyPreferenceModel.Create(data_type="user_data", region_id="r1")
        assert exc_info.value.status_code == 422

    def test_both_set_rejected(self):
        with pytest.raises(HTTPException) as exc_info:
            DataResidencyPreferenceModel.Create(
                data_type="user_data",
                region_id="r1",
                user_id="u1",
                team_id="t1",
            )
        assert exc_info.value.status_code == 422

    def test_user_only_accepted(self):
        record = DataResidencyPreferenceModel.Create(
            data_type="user_data", region_id="r1", user_id="u1"
        )
        assert record.user_id == "u1"
        assert record.team_id is None

    def test_team_only_accepted(self):
        record = DataResidencyPreferenceModel.Create(
            data_type="files", region_id="r1", team_id="t1"
        )
        assert record.team_id == "t1"
        assert record.user_id is None


class TestLifecycle:
    def test_on_initialize_returns_true(self):
        assert EXT_Auth_Privacy.on_initialize() is True


# auth_privacy with the extensions core tables (permissions) come from.
REGION_EXTENSIONS = ",".join(["auth_privacy", *CORE_COMPANION_EXTENSIONS])


class TestRegionCatalog:
    """The region catalog is every user's to read: a region ROOT adds is
    written as SYSTEM, on a model that shares SYSTEM rows."""

    def test_a_region_root_adds_is_every_users_to_read(self, isolated_extension_server):
        import uuid

        from zephyrex.lib.Environment import env
        from zephyrex.testing.factories import create_user

        server = isolated_extension_server(REGION_EXTENSIONS)
        registry = server.app.state.model_registry
        name = f"eu-test-{uuid.uuid4().hex[:8]}"
        with DataRegionManager(
            requester_id=env("ROOT_ID"), model_registry=registry
        ) as regions:
            region = regions.create(name=name, compliance_level="gdpr")
        assert str(region.created_by_user_id) == str(env("SYSTEM_ID"))

        user = create_user(server)
        headers = {"Authorization": f"Bearer {user.jwt}"}
        listed = server.get("/v1/privacy/data-regions", headers=headers)
        assert listed.status_code == 200, listed.text
        assert name in listed.text
        got = server.get(f"/v1/privacy/data-regions/{region.id}", headers=headers)
        assert got.status_code == 200, got.text

    def test_only_the_operator_adds_a_region(self, isolated_extension_server):
        from zephyrex.testing.factories import create_user

        server = isolated_extension_server(REGION_EXTENSIONS)
        user = create_user(server)
        with DataRegionManager(
            requester_id=user.id, model_registry=server.app.state.model_registry
        ) as regions:
            with pytest.raises(HTTPException) as refused:
                regions.create(name="mine")
        assert refused.value.status_code == 403
