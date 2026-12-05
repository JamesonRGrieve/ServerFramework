# SPDX-License-Identifier: AGPL-3.0-or-later
"""The account and team reads every external-identity extension shares."""

import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from fastapi import HTTPException

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.IdentityLink import (
    live_team_ids,
    live_teams,
    live_user,
    live_users,
    sign_in_user,
)
from zephyrex.extensions.proxy_auth_provider.EXT_ProxyAuthProvider import (
    EXT_ProxyAuthProvider,
)
from zephyrex.lib.Environment import env
from zephyrex.logic.BLL_Auth import TeamModel, UserModel, UserTeamModel
from zephyrex.testing.factories import add_user_to_team, create_team, create_user

REFUSED = (401, "Invalid credentials")


def _stamp(model_registry: Any, model: Any, **columns: Any) -> None:
    """Write ``columns`` straight to the rows matching ``where``."""
    where = columns.pop("where")
    db = model.DB(model_registry.DB.manager.Base)
    with model_registry.DB.manager._get_db_session() as session:
        session.query(db).filter_by(**where).update(
            {getattr(db, name): value for name, value in columns.items()},
            synchronize_session=False,
        )


class TestIdentityLink(ExtensionServerMixin):
    extension_class = EXT_ProxyAuthProvider

    @pytest.fixture
    def user(self, server):
        return create_user(server, email=f"link_{uuid.uuid4().hex[:8]}@example.com")

    # -- accounts -------------------------------------------------------------

    def test_a_live_account_is_found_by_id_and_by_column(self, model_registry, user):
        assert live_user(model_registry, user.id).id == user.id
        assert [u.id for u in live_users(model_registry, email=user.email)] == [user.id]

    def test_a_deleted_account_is_never_found(self, model_registry, user):
        _stamp(
            model_registry,
            UserModel,
            where={"id": user.id},
            deleted_at=datetime.now(timezone.utc),
        )
        assert live_user(model_registry, user.id) is None
        assert live_users(model_registry, email=user.email) == []

    def test_an_unknown_account_is_none(self, model_registry):
        assert live_user(model_registry, str(uuid.uuid4())) is None

    # -- signing in -----------------------------------------------------------

    def test_a_live_active_account_signs_in(self, model_registry, user):
        assert sign_in_user(model_registry, user.id, *REFUSED).id == user.id

    @pytest.mark.parametrize(
        "lapse",
        [{"deleted_at": datetime.now(timezone.utc)}, {"active": False}],
        ids=["deleted", "disabled"],
    )
    def test_a_lapsed_account_gets_the_protocols_refusal(
        self, model_registry, user, lapse
    ):
        _stamp(model_registry, UserModel, where={"id": user.id}, **lapse)
        with pytest.raises(HTTPException) as refused:
            sign_in_user(model_registry, user.id, *REFUSED)
        assert (refused.value.status_code, refused.value.detail) == REFUSED

    @pytest.mark.parametrize("internal", ["ROOT_ID", "SYSTEM_ID"])
    def test_an_internal_account_never_signs_in(self, model_registry, internal):
        with pytest.raises(HTTPException) as refused:
            sign_in_user(model_registry, env(internal), *REFUSED)
        assert refused.value.status_code == 403

    # -- teams ----------------------------------------------------------------

    def test_only_live_memberships_of_live_teams_count(
        self, server, model_registry, user, admin_a
    ):
        teams = {
            label: create_team(
                server, admin_a.id, name=f"{label} {uuid.uuid4().hex[:6]}"
            )
            for label in ("kept", "deleted", "expired", "disabled")
        }
        for team in teams.values():
            add_user_to_team(server, user.id, team.id, env("USER_ROLE_ID"))
        _stamp(
            model_registry,
            TeamModel,
            where={"id": teams["deleted"].id},
            deleted_at=datetime.now(timezone.utc),
        )
        _stamp(
            model_registry,
            UserTeamModel,
            where={"user_id": user.id, "team_id": teams["expired"].id},
            expires_at=datetime.now(timezone.utc) - timedelta(minutes=1),
        )
        _stamp(
            model_registry,
            UserTeamModel,
            where={"user_id": user.id, "team_id": teams["disabled"].id},
            enabled=False,
        )

        kept = teams["kept"]
        assert live_teams(model_registry, user.id) == {str(kept.id): kept.name}
        assert live_team_ids(model_registry, user.id) == frozenset({str(kept.id)})

    def test_a_user_with_no_teams_has_none(self, model_registry, user):
        assert live_teams(model_registry, user.id) == {}
        assert live_team_ids(model_registry, user.id) == frozenset()
