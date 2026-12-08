# SPDX-License-Identifier: AGPL-3.0-or-later
"""A team's admins may delete its records (finding 8).

The DELETE permission filter admits a team-scoped record's team admins, but
the delete path then refused anyone but the record's creator ("Only the
creator can delete this record"). An admin of the record's team now passes
that check too; a member who is not an admin and did not create it is still
refused, and a record that is not team-scoped stays its creator's.
"""

import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
import sqlalchemy as sa
from fastapi import HTTPException

from zephyrex.lib.Environment import env
from zephyrex.logic.BLL_Auth import RoleModel, UserTeamModel
from zephyrex.testing.factories import create_user, generate_test_email


def _role_made_by(model_registry: Any, team_id: Any, creator_id: str) -> str:
    """A role on ``team_id`` its ``creator_id`` made, written directly so the
    creator is a member rather than the server."""
    RoleDB = RoleModel.DB(model_registry.DB.manager.Base)
    role_id = str(uuid.uuid4())
    session = model_registry.DB.session()
    try:
        session.execute(
            sa.insert(RoleDB.__table__).values(
                id=role_id,
                name=f"finding8_{role_id[:8]}",
                team_id=str(team_id),
                parent_id=env("USER_ROLE_ID"),
                mfa_count=1,
                password_change_frequency_days=365,
                created_at=datetime.now(timezone.utc),
                created_by_user_id=creator_id,
            )
        )
        session.commit()
    finally:
        session.close()
    return role_id


def _delete(model_registry: Any, requester_id: str, role_id: str) -> None:
    RoleModel.DB(model_registry.DB.manager.Base).delete(
        requester_id=requester_id, model_registry=model_registry, id=role_id
    )


def _live(model_registry: Any, role_id: str) -> bool:
    RoleDB = RoleModel.DB(model_registry.DB.manager.Base)
    row = RoleDB.get(
        requester_id=env("ROOT_ID"),
        model_registry=model_registry,
        id=role_id,
        return_type="dict",
        include_deleted=True,
    )
    return row is not None and row["deleted_at"] is None


def test_the_teams_admin_deletes_a_record_a_member_made(
    model_registry, admin_b, team_b, mod_b
):
    role_id = _role_made_by(model_registry, team_b.id, mod_b.id)
    _delete(model_registry, admin_b.id, role_id)
    assert not _live(model_registry, role_id)


def test_a_member_who_is_not_an_admin_is_still_refused(
    model_registry, admin_b, team_b, user_b, mod_b
):
    role_id = _role_made_by(model_registry, team_b.id, mod_b.id)
    with pytest.raises(HTTPException) as refused:
        _delete(model_registry, user_b.id, role_id)
    assert refused.value.status_code in (403, 404)
    assert _live(model_registry, role_id)


def test_another_teams_admin_is_refused(model_registry, admin_a, team_a, team_b, mod_b):
    role_id = _role_made_by(model_registry, team_b.id, mod_b.id)
    with pytest.raises(HTTPException) as refused:
        _delete(model_registry, admin_a.id, role_id)
    assert refused.value.status_code in (403, 404)
    assert _live(model_registry, role_id)


def test_an_admin_whose_membership_has_expired_is_refused(
    server, model_registry, team_b, mod_b
):
    """The same liveness the DELETE filter applies: an expired admin
    membership administers nothing."""
    lapsed = create_user(server, email=generate_test_email("lapsed_admin"))
    UserTeamDB = UserTeamModel.DB(model_registry.DB.manager.Base)
    session = model_registry.DB.session()
    try:
        session.execute(
            sa.insert(UserTeamDB.__table__).values(
                id=str(uuid.uuid4()),
                user_id=str(lapsed.id),
                team_id=str(team_b.id),
                role_id=env("ADMIN_ROLE_ID"),
                enabled=True,
                expires_at=datetime.now(timezone.utc) - timedelta(days=1),
                created_at=datetime.now(timezone.utc),
                created_by_user_id=env("ROOT_ID"),
            )
        )
        session.commit()
    finally:
        session.close()
    role_id = _role_made_by(model_registry, team_b.id, mod_b.id)
    with pytest.raises(HTTPException) as refused:
        _delete(model_registry, str(lapsed.id), role_id)
    assert refused.value.status_code in (403, 404)
    assert _live(model_registry, role_id)
