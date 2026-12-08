# SPDX-License-Identifier: AGPL-3.0-or-later
"""What every external-identity extension needs from the account it signs
in to, said once.

A protocol extension (LDAP, RADIUS, Kerberos, SAML, X.509, forward and
proxy auth, OAuth, WebAuthn) maps something a directory, a certificate or
a proxy vouches for to a local account, then signs that account in. Each
used to carry its own copy of these reads; they live here:

- :func:`live_users` / :func:`live_user`: accounts read as ROOT, live only
  (every read is live, ROOT's too; the filter is kept as a guard): a
  deleted account is never found,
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
- :func:`register_certificate_issuer` / :func:`issued_certificate_owner`:
  for a certificate this server issued itself, the account it was issued
  to, so a certificate sign-in never reaches another account whatever its
  names say.
- :func:`register_authenticator`: the same for what proves an account
  (passkeys, MFA secrets and recovery codes, recovery answers, sign-in and
  pairing tokens), except that a merge drops the absorbed account's: one
  person's factor never starts proving another's account.
"""

from datetime import datetime, timezone
from typing import (
    Any,
    Callable,
    Dict,
    FrozenSet,
    List,
    Optional,
    Sequence,
    Tuple,
    Type,
    Union,
)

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


REHOME = "rehome"
DROP = "drop"

# A child table of a kind's rows: (model, its column naming the parent row,
# its secret columns). Its rows go when their parent does.
# A secret column: its name, wiped to NULL, or (name, value) for a column
# the database keeps NOT NULL, wiped to that value. Declared, not read from
# the ORM: a write-only field is Optional on the model whatever its column
# (a recovery answer, an MFA recovery code's hash and salt).
Secret = Union[str, Tuple[str, Any]]
Dependent = Tuple[Type[Any], str, Sequence[Secret]]


def _wipes(secrets: Sequence[Secret]) -> Dict[str, Any]:
    """What each secret column is wiped to (NULL unless declared)."""
    return dict(
        (secret, None) if isinstance(secret, str) else (secret[0], secret[1])
        for secret in secrets
    )


class IdentityLinkKind:
    """One extension's rows that belong to an account: ``model``, whose
    ``user_column`` names the account and whose ``key`` columns name the
    external identity; the ``secrets`` columns wiped before a row is
    deleted; on a merge, ``REHOME`` (moved to the survivor) or ``DROP``
    (deleted); and ``dependents``, child rows that go with each row."""

    def __init__(
        self,
        extension: str,
        model: Type[Any],
        key: Sequence[str] = (),
        secrets: Sequence[Secret] = (),
        *,
        merge: str = REHOME,
        user_column: str = "user_id",
        dependents: Sequence[Dependent] = (),
    ) -> None:
        if merge not in (REHOME, DROP):
            raise ValueError(f"merge is {REHOME!r} or {DROP!r}, not {merge!r}")
        if merge == REHOME and not key:
            raise ValueError("a re-homed link names its external identity (key)")
        self.extension = extension
        self.model = model
        self.key = tuple(key)
        self.wipes = _wipes(secrets)
        self.secrets = tuple(self.wipes)
        self.merge_mode = merge
        self.user_column = user_column
        self.dependents = tuple(dependents)

    def _db(self, model_registry: Any) -> Any:
        return self.model.DB(model_registry.DB.manager.Base)

    def loaded(self, model_registry: Any) -> bool:
        return self.extension in model_registry.loaded_extension_names()

    def links_of(self, model_registry: Any, user_id: str) -> List[Any]:
        """The live links of ``user_id`` (ROOT's reads are live; the
        ``deleted_at`` filter is kept as a guard)."""
        DB = self._db(model_registry)
        rows: Optional[List[Any]] = DB.list(
            requester_id=env("ROOT_ID"),
            model_registry=model_registry,
            filters=[
                getattr(DB, self.user_column) == str(user_id),
                DB.deleted_at.is_(None),
            ],
            return_type="dto",
            override_dto=self.model,
        )
        return rows or []

    def _delete(self, model_registry: Any, link: Any) -> None:
        """``link`` deleted, its secrets wiped first; its dependents too."""
        for child, parent_column, child_secrets in self.dependents:
            ChildDB = child.DB(model_registry.DB.manager.Base)
            rows: Optional[List[Any]] = ChildDB.list(
                requester_id=env("ROOT_ID"),
                model_registry=model_registry,
                filters=[
                    getattr(ChildDB, parent_column) == str(link.id),
                    ChildDB.deleted_at.is_(None),
                ],
                return_type="dto",
                override_dto=child,
            )
            for row in rows or []:
                _wipe_and_delete(ChildDB, model_registry, row.id, _wipes(child_secrets))
        _wipe_and_delete(self._db(model_registry), model_registry, link.id, self.wipes)

    def identity_of(self, link: Any) -> Tuple[Any, ...]:
        return tuple(getattr(link, column) for column in self.key)

    def erase(self, user_id: str, model_registry: Any) -> None:
        """A deleted account's links are deleted, their secrets wiped first,
        so no copy that could reach the identity is kept even in the deleted
        row. Safe to run twice."""
        if not self.loaded(model_registry):
            return
        for link in self.links_of(model_registry, user_id):
            self._delete(model_registry, link)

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
        whose external identity the survivor already holds is dropped. A
        ``DROP`` kind's are all deleted."""
        registry = ctx.model_registry
        DB = self._db(registry)
        if self.merge_mode == DROP:
            for link in self.links_of(registry, ctx.target_user_id):
                self._delete(registry, link)
            return
        held = {
            self.identity_of(link)
            for link in self.links_of(registry, ctx.initiating_user_id)
        }
        for link in self.links_of(registry, ctx.target_user_id):
            if self.identity_of(link) in held:
                self._delete(registry, link)
            else:
                DB.update(
                    requester_id=env("ROOT_ID"),
                    model_registry=registry,
                    id=link.id,
                    new_properties={self.user_column: str(ctx.initiating_user_id)},
                )


def _wipe_and_delete(
    DB: Any, model_registry: Any, row_id: Any, wipes: Dict[str, Any]
) -> None:
    """The row's secrets overwritten (``wipes``: column → value), then the
    row soft-deleted. A wiped value never verifies: "" is no bcrypt hash,
    so a hash check fails, and NULL matches no fingerprint lookup."""
    if wipes:
        DB.update(
            requester_id=env("ROOT_ID"),
            model_registry=model_registry,
            id=row_id,
            new_properties=dict(wipes),
        )
    DB.delete(requester_id=env("ROOT_ID"), model_registry=model_registry, id=row_id)


# Keyed by extension, or extension:model for a second kind of one extension.
IDENTITY_LINKS: Dict[str, IdentityLinkKind] = {}


def register_identity_link(
    extension: str,
    model: Type[Any],
    key: Sequence[str],
    secrets: Sequence[Secret] = (),
) -> IdentityLinkKind:
    """Declare ``extension``'s identity links (see :class:`IdentityLinkKind`):
    they are deleted with their account (the account-deletion event) and
    re-homed by a merge (with ``auth_merge``). Registering again replaces
    the declaration. Call it at import, beside the model."""
    return _register(IdentityLinkKind(extension, model, key, secrets))


def register_authenticator(
    extension: str,
    model: Type[Any],
    secrets: Sequence[Secret] = (),
    *,
    user_column: str = "user_id",
    dependents: Sequence[Dependent] = (),
) -> IdentityLinkKind:
    """Declare rows that prove ``extension``'s accounts (a passkey, an MFA
    secret, a recovery answer, a pending sign-in token): deleted with their
    account, and with the absorbed account on a merge (never moved to the
    survivor)."""
    return _register(
        IdentityLinkKind(
            extension,
            model,
            secrets=secrets,
            merge=DROP,
            user_column=user_column,
            dependents=dependents,
        )
    )


def _register(kind: IdentityLinkKind) -> IdentityLinkKind:
    name = kind.extension
    existing = IDENTITY_LINKS.get(name)
    # By name, not identity: a reloaded module re-registers, never doubles.
    if existing is not None and existing.model.__name__ != kind.model.__name__:
        name = f"{kind.extension}:{kind.model.__name__}"
    IDENTITY_LINKS[name] = kind
    kind.join_merges()
    return kind


def _merge_links_of(extension: str) -> Any:
    """The extension's merge handler: every kind it registered."""

    def merge(ctx: Any) -> None:
        for kind in list(IDENTITY_LINKS.values()):
            if kind.extension == extension:
                kind.merge(ctx)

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


# ---------------------------------------------------------------------------
# Certificates this server issued
# ---------------------------------------------------------------------------

# (extension, owner_of): owner_of(fingerprint_sha256, model_registry) is the
# account the extension issued that certificate to, or None.
CertificateOwner = Callable[[str, Any], Optional[str]]
_CERTIFICATE_ISSUERS: Dict[str, CertificateOwner] = {}


def register_certificate_issuer(extension: str, owner_of: CertificateOwner) -> None:
    """Declare that ``extension`` issues client certificates and records
    whom to: ``owner_of(fingerprint_sha256, model_registry)`` is that
    account (a string id), or None for a certificate it did not issue.
    Asked only while the extension is loaded. Registering again replaces
    the declaration."""
    _CERTIFICATE_ISSUERS[extension] = owner_of


def issued_certificate_owner(
    fingerprint_sha256: str, model_registry: Any
) -> Optional[str]:
    """The account a loaded issuing extension issued the certificate with
    this SHA-256 fingerprint to, or None when none of them issued it. A
    certificate sign-in signs such a certificate in as that account only."""
    loaded = model_registry.loaded_extension_names()
    for extension, owner_of in list(_CERTIFICATE_ISSUERS.items()):
        if extension not in loaded:
            continue
        owner = owner_of(fingerprint_sha256, model_registry)
        if owner is not None:
            return str(owner)
    return None
