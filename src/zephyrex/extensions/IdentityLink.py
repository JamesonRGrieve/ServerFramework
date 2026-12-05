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
  Each protocol keeps its own answer for a refusal (status and detail).
- :func:`sign_in_answer`: what a proven first factor earns: the second
  factor's challenge for a user who has one, otherwise the session.
- :func:`live_teams` / :func:`live_team_ids`: the teams a user is a live
  member of (an enabled, undeleted, unexpired membership of an undeleted
  team), for protocols that gate or shape access by team.
"""

from datetime import datetime, timezone
from typing import Any, Dict, FrozenSet, List, Optional

from fastapi import HTTPException, Response

from zephyrex.lib.DateTimeUtils import ensure_utc
from zephyrex.lib.Environment import env
from zephyrex.logic.BLL_Auth import (
    TeamModel,
    UserManager,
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
    model_registry: Any, user_id: Any, status_code: int, detail: str
) -> UserModel:
    """The account an external identity signs in as. An internal account
    is refused as everywhere (403, ``refuse_internal_account``); a deleted
    or disabled one with ``status_code`` and ``detail``, the protocol's own
    answer."""
    refuse_internal_account(str(user_id))
    user = live_user(model_registry, user_id)
    if user is None or user.active is False:
        raise HTTPException(status_code=status_code, detail=detail)
    return user


def sign_in_answer(
    user: Dict[str, Any], model_registry: Any, response: Response
) -> Dict[str, Any]:
    """The answer to a proven first factor for ``user``: the second
    factor's challenge (``mfa_required``, ``challenge_token``, ``methods``)
    when the user has one, otherwise the session ``_complete_login`` issues.
    Synchronous: a coroutine route runs it through ``call_off_loop``."""
    challenge = UserManager.mfa_challenge(str(user["id"]), model_registry)
    if challenge is not None:
        return challenge
    login: Dict[str, Any] = UserManager._complete_login(user, model_registry, response)
    return login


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
