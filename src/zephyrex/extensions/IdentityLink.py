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
- :func:`register_identity_link`: what becomes of an extension's links
  when their account goes: on its deletion the links are deleted (their
  secrets wiped first); on a merge they move to the surviving account,
  except one the survivor already holds (the same external identity),
  which is dropped.
"""

from datetime import datetime, timezone
from typing import Any, Dict, FrozenSet, List, Optional, Sequence, Tuple, Type

from fastapi import HTTPException, Response

from zephyrex.lib.DateTimeUtils import ensure_utc
from zephyrex.lib.Environment import env
from zephyrex.logic.BLL_Auth import (
    TeamModel,
    UserManager,
    UserModel,
    UserTeamModel,
    on_account_deleted,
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


# ----- identity links: deletion and merge ------------------------------------


class IdentityLinkKind:
    """One extension's links: ``model`` (a ``UserModel.Reference``) whose
    ``key`` columns name the external identity, and the ``secrets`` columns
    wiped before a link is deleted."""

    def __init__(
        self,
        extension: str,
        model: Type[Any],
        key: Sequence[str],
        secrets: Sequence[str] = (),
    ) -> None:
        self.extension = extension
        self.model = model
        self.key = tuple(key)
        self.secrets = tuple(secrets)

    def _db(self, model_registry: Any) -> Any:
        return self.model.DB(model_registry.DB.manager.Base)

    def loaded(self, model_registry: Any) -> bool:
        return self.extension in model_registry.loaded_extension_names()

    def links_of(self, model_registry: Any, user_id: str) -> List[Any]:
        """The live links of ``user_id`` (ROOT reads include deleted rows)."""
        DB = self._db(model_registry)
        rows: Optional[List[Any]] = DB.list(
            requester_id=env("ROOT_ID"),
            model_registry=model_registry,
            filters=[DB.user_id == str(user_id), DB.deleted_at.is_(None)],
            return_type="dto",
            override_dto=self.model,
        )
        return rows or []

    def identity_of(self, link: Any) -> Tuple[Any, ...]:
        return tuple(getattr(link, column) for column in self.key)

    def erase(self, user_id: str, model_registry: Any) -> None:
        """A deleted account's links are deleted, their secrets wiped first,
        so no copy that could reach the identity is kept even in the deleted
        row. Safe to run twice."""
        if not self.loaded(model_registry):
            return
        DB = self._db(model_registry)
        for link in self.links_of(model_registry, user_id):
            if self.secrets:
                DB.update(
                    requester_id=env("ROOT_ID"),
                    model_registry=model_registry,
                    id=link.id,
                    new_properties={column: None for column in self.secrets},
                )
            DB.delete(
                requester_id=env("ROOT_ID"), model_registry=model_registry, id=link.id
            )

    def join_merges(self) -> None:
        """Register this kind's merge handler with ``auth_merge`` when it is
        installed (idempotent: one handler per extension)."""
        try:
            from zephyrex.extensions.auth_merge.BLL_Auth_Merge import (
                make_merge_registrar,
            )
        except ImportError:
            return
        make_merge_registrar(self.extension, _merge_links_of(self.extension))()

    def merge(self, ctx: Any) -> None:
        """The absorbed account's links move to the surviving account; one
        whose external identity the survivor already holds is dropped."""
        registry = ctx.model_registry
        DB = self._db(registry)
        held = {
            self.identity_of(link)
            for link in self.links_of(registry, ctx.initiating_user_id)
        }
        for link in self.links_of(registry, ctx.target_user_id):
            if self.identity_of(link) in held:
                DB.delete(
                    requester_id=env("ROOT_ID"), model_registry=registry, id=link.id
                )
            else:
                DB.update(
                    requester_id=env("ROOT_ID"),
                    model_registry=registry,
                    id=link.id,
                    new_properties={"user_id": str(ctx.initiating_user_id)},
                )


IDENTITY_LINKS: Dict[str, IdentityLinkKind] = {}


def register_identity_link(
    extension: str,
    model: Type[Any],
    key: Sequence[str],
    secrets: Sequence[str] = (),
) -> IdentityLinkKind:
    """Declare ``extension``'s identity links (see :class:`IdentityLinkKind`):
    they are deleted with their account (the account-deletion event) and
    re-homed by a merge (with ``auth_merge``). Registering again replaces
    the declaration. Call it at import, beside the model."""
    kind = IdentityLinkKind(extension, model, key, secrets)
    IDENTITY_LINKS[extension] = kind
    kind.join_merges()
    return kind


def _merge_links_of(extension: str) -> Any:
    def merge(ctx: Any) -> None:
        IDENTITY_LINKS[extension].merge(ctx)

    merge.__qualname__ = f"merge_identity_links[{extension}]"
    return merge


@on_account_deleted
def erase_identity_links(user_id: str, model_registry: Any) -> None:
    """Every registered extension's links of a deleted account, deleted.
    One extension's failure does not stop the others'."""
    from zephyrex.lib.Logging import logger

    for kind in list(IDENTITY_LINKS.values()):
        try:
            kind.erase(str(user_id), model_registry)
        except Exception:  # noqa: BLE001 - the other extensions' links still go
            logger.exception(
                "Erasing %s's identity links of %s failed", kind.extension, user_id
            )
