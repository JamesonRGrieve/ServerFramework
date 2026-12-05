# SPDX-License-Identifier: AGPL-3.0-or-later
"""What every external-identity extension needs from the account it signs
in to, said once.

A protocol extension (LDAP, RADIUS, Kerberos, SAML, X.509, forward and
proxy auth, OAuth, WebAuthn) maps something a directory, a certificate or
a proxy vouches for to a local account, then signs that account in. Each
used to carry its own copy of these reads; they live here:

- :func:`live_users` / :func:`live_user`: accounts read as ROOT, live only
  (a ROOT read includes deleted rows): a deleted account is never found,
  so an identity linked to one signs no one in.
- :func:`sign_in_user`: the account an identity may sign in as: not an
  internal account (ROOT, SYSTEM, the template user), not deleted, active.
  Each protocol keeps its own answer for a refusal, passed as ``refused``.
- :func:`live_teams` / :func:`live_team_ids`: the teams a user is a live
  member of (an enabled, undeleted, unexpired membership of an undeleted
  team), for protocols that gate or shape access by team.
"""

from datetime import datetime, timezone
from typing import Any, Dict, FrozenSet, List, Optional

from fastapi import HTTPException

from zephyrex.lib.DateTimeUtils import ensure_utc
from zephyrex.lib.Environment import env
from zephyrex.logic.BLL_Auth import (
    TeamModel,
    UserModel,
    UserTeamModel,
    refuse_internal_account,
)


def live_users(model_registry: Any, **match: Any) -> List[UserModel]:
    """The undeleted accounts whose columns equal ``match``."""
    UserDB = UserModel.DB(model_registry.DB.manager.Base)
    users: Optional[List[UserModel]] = UserDB.list(
        requester_id=env("ROOT_ID"),
        model_registry=model_registry,
        filters=[UserDB.deleted_at.is_(None)]
        + [getattr(UserDB, column) == value for column, value in match.items()],
        return_type="dto",
        override_dto=UserModel,
    )
    return users or []


def live_user(model_registry: Any, user_id: Any) -> Optional[UserModel]:
    """The account ``user_id``, unless it is deleted."""
    users = live_users(model_registry, id=str(user_id))
    return users[0] if users else None


def sign_in_user(
    model_registry: Any, user_id: Any, refused: HTTPException
) -> UserModel:
    """The account an external identity signs in as. An internal account
    is refused as everywhere (403, ``refuse_internal_account``); a deleted
    or disabled one with ``refused``, the protocol's own answer."""
    refuse_internal_account(str(user_id))
    user = live_user(model_registry, user_id)
    if user is None or user.active is False:
        raise refused
    return user


def live_teams(model_registry: Any, user_id: Any) -> Dict[str, str]:
    """The teams (id to name) the user belongs to through an enabled,
    unexpired, undeleted membership of a team that is not deleted."""
    base = model_registry.DB.manager.Base
    UserTeamDB = UserTeamModel.DB(base)
    now = datetime.now(timezone.utc)
    memberships: List[UserTeamModel] = (
        UserTeamDB.list(
            requester_id=env("ROOT_ID"),
            model_registry=model_registry,
            user_id=str(user_id),
            enabled=True,
            filters=[UserTeamDB.deleted_at.is_(None)],
            return_type="dto",
            override_dto=UserTeamModel,
        )
        or []
    )
    member_of = [
        str(m.team_id)
        for m in memberships
        if m.expires_at is None or ensure_utc(m.expires_at) > now
    ]
    if not member_of:
        return {}
    TeamDB = TeamModel.DB(base)
    teams: List[TeamModel] = (
        TeamDB.list(
            requester_id=env("ROOT_ID"),
            model_registry=model_registry,
            filters=[TeamDB.id.in_(member_of), TeamDB.deleted_at.is_(None)],
            return_type="dto",
            override_dto=TeamModel,
        )
        or []
    )
    return {str(team.id): team.name or "" for team in teams}


def live_team_ids(model_registry: Any, user_id: Any) -> FrozenSet[str]:
    """The ids of :func:`live_teams`."""
    return frozenset(live_teams(model_registry, user_id))
