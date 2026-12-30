# SPDX-License-Identifier: AGPL-3.0-or-later
"""API-key authentication BLL.

Owns ``APIKeyModel`` plus the issue/validate/revoke/rotate flow. Keys are
generated from ``secrets.token_urlsafe(32)``, returned to the user once at
issuance, and persisted as a SHA-256 hash for indexed lookup. Constant-time
comparison guards validation.

Pattern reference: ``auth_session/BLL_Session.py`` (canonical model
shape) and ``auth_magic_link/BLL_Auth_MagicLink.py`` (token issuance).

Endpoint surface: CRUD via ``RouterMixin`` is restricted to read/list/search
plus DELETE (revocation). Issue and rotate are surfaced through
``@custom_route`` because the raw key never persists — the issuance flow
must run server-side and return the secret exactly once. ``key_hash`` is
not in any client-facing input model (see ``APIKeyModel.Create``) and is
write-only on output. Issued keys authenticate requests as their owning
user through core's ``resolve_api_key_principal_slot``.

A key issued with ``limited_to`` (``agent:<id>``) reaches that one record
through the routes made for it and authenticates nothing else, so a leaked
one does less harm: see ``logic/LimitedKeys``.
"""

import hmac
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any, ClassVar, List, Optional, Type

from zephyrex.lib.SecretDigest import secret_digest
from zephyrex.lib.DateTimeUtils import ensure_utc

from fastapi import HTTPException
from pydantic import BaseModel, Field

from zephyrex.lib.CustomRoute import custom_route
from zephyrex.lib.Environment import env
from zephyrex.lib.InboundSecurity import DEFAULT_AUTH_RATE_LIMIT, rate_limit
from zephyrex.lib.Preconditions import check_route_record
from zephyrex.lib.ValidationErrors import field_error
from zephyrex.pydantic2.fastapi import AuthType, RouteType, RouterMixin
from zephyrex.logic.BLL_Auth.recent_auth import require_recent_authentication
from zephyrex.logic.AbstractLogicManager import (
    AbstractBLLManager,
    ApplicationModel,
    DateSearchModel,
    ModelMeta,
    StringSearchModel,
    UpdateMixinModel,
)
from zephyrex.logic.BLL_Auth import (
    RoleModel,
    TeamModel,
    UserModel,
    on_account_deleted,
    register_api_key_hooks,
)
from zephyrex.logic.LimitedKeys import may_limit_to, resolve_limited_key_slot


class APIKeyModel(
    ApplicationModel,
    UpdateMixinModel,
    UserModel.Reference.Optional,
    TeamModel.Reference.Optional,
    RoleModel.Reference.Optional,
    metaclass=ModelMeta,
):
    """Persistent API key record. The raw key is returned exactly once at
    issuance; only its SHA-256 hash is persisted."""

    Manager: ClassVar[Type["APIKeyManager"]] = None  # type: ignore[assignment]
    name: str = Field(..., description="Human-readable label for this key")
    # Write-only: excluded from every serialization (GET/LIST/SEARCH bodies
    # and GraphQL types). Server code reads the attribute directly. Optional
    # on the model because REST responses re-validate the serialized record,
    # which never carries it; the column itself is NOT NULL and always set
    # by ``_mint_key``.
    key_hash: Optional[str] = Field(
        None, exclude=True, description="SHA-256 hex digest of the issued key"
    )
    last_used_at: Optional[datetime] = Field(
        None,
        description="When the key was most recently presented and accepted",
        json_schema_extra={"bookkeeping": True},
    )
    expires_at: Optional[datetime] = Field(
        None, description="When the key stops being honoured. None = no expiry."
    )
    is_revoked: bool = Field(False, description="Soft-revoke flag")
    limited_to: Optional[str] = Field(
        None,
        description="The one record the key reaches, such as agent:<id>. "
        "None = everything its user can do",
    )

    table_comment: ClassVar[str] = (
        "API keys for programmatic access; hashed at rest, scoped to user/team/role"
    )

    class Create(
        BaseModel,
        UserModel.Reference.ID.Optional,
        TeamModel.Reference.ID.Optional,
        RoleModel.Reference.ID.Optional,
    ):
        # ``key_hash`` is intentionally NOT writable here. Direct CRUD
        # creation is allowed for administrative imports — but the hash
        # must come from a server-generated raw key via ``issue_key``,
        # never from client input. CRUD POST is gated to ROOT_ID by the
        # manager's ``create_validation``; non-root callers must use the
        # ``/issue`` custom route.
        name: str
        expires_at: Optional[datetime] = None

    class Update(BaseModel):
        name: Optional[str] = None
        expires_at: Optional[datetime] = None

    class Search(
        ApplicationModel.Search,
        UpdateMixinModel.Search,
        UserModel.Reference.ID.Search,
        TeamModel.Reference.ID.Search,
        RoleModel.Reference.ID.Search,
    ):
        name: Optional[StringSearchModel] = None
        is_revoked: Optional[bool] = None
        expires_at: Optional[DateSearchModel] = None
        limited_to: Optional[StringSearchModel] = None


class APIKeyIssueResponse(BaseModel):
    """Returned exactly once at issuance. ``key`` is the raw value to
    present to the API; the server only stores its hash from this point on."""

    id: str
    name: str
    key: str = Field(
        ..., description="Raw API key — store securely; never returned again"
    )
    expires_at: Optional[datetime] = None


class APIKeyIssueRequest(BaseModel):
    name: str
    user_id: Optional[str] = None
    team_id: Optional[str] = None
    role_id: Optional[str] = None
    expires_at: Optional[datetime] = None
    limited_to: Optional[str] = Field(
        None,
        description="Reach one record only, such as agent:<id>, and nothing else",
    )


class APIKeyValidateRequest(BaseModel):
    api_key: str = Field(..., description="Raw API key to validate")


class APIKeyValidateResponse(BaseModel):
    valid: bool
    user_id: Optional[str] = None
    team_id: Optional[str] = None
    role_id: Optional[str] = None


class APIKeyRotateRequest(BaseModel):
    key_id: str = Field(..., description="ID of the key to rotate")


class APIKeyManager(AbstractBLLManager, RouterMixin):
    _model = APIKeyModel
    prefix: ClassVar[Optional[str]] = "/v1/auth/api-keys"
    tags: ClassVar[Optional[List[str]]] = ["API Keys"]
    auth_type: ClassVar[AuthType] = AuthType.JWT
    # ``CREATE`` is intentionally absent from the public CRUD surface — see
    # the custom routes below. Direct creation through the BLL ``create``
    # path is still possible for administrative scripts but is gated by
    # ``create_validation`` to ROOT_ID. ``UPDATE`` is dropped so callers
    # cannot flip ``is_revoked`` or ``last_used_at`` directly; revocation
    # goes through ``DELETE`` (soft-revoke) and rotation through ``/rotate``.
    routes_to_register: ClassVar[Optional[List[RouteType]]] = [
        RouteType.GET,
        RouteType.LIST,
        RouteType.SEARCH,
        RouteType.DELETE,
    ]

    def create_validation(self, entity) -> None:
        """Refuse non-root direct CREATE; raw keys must flow through ``issue_key``.

        The CRUD ``Create`` schema deliberately omits ``key_hash``, so a
        bypass through that channel cannot mint a usable key — but we
        also reject the call outright so the resulting "shell" rows never
        exist. ``issue_key`` calls ``self.DB.create`` directly with the
        server-generated hash, bypassing this guard.
        """
        from zephyrex.database.StaticPermissions import is_root_id

        if not is_root_id(self.requester.id):
            raise HTTPException(
                status_code=403,
                detail="Direct CREATE on /v1/auth/api-keys is not permitted; "
                "use POST /v1/auth/api-keys/issue",
            )

    def _assert_can_act_on(
        self,
        user_id: Optional[str],
        team_id: Optional[str],
        revoking: bool = False,
    ) -> None:
        """Caller must be acting on themselves (user_id == requester) or be
        ROOT_ID. A key scoped to a team speaks for that team (``/validate``
        answers its ``team_id``), so issuing, rotating or revoking one takes
        a live admin of the team, as managing the team does; membership
        alone is not enough. Revoking only gives authority up, so a team
        admin may revoke any of the team's keys, a member's own among them,
        and a user may always revoke a team-scoped key of their own."""
        from zephyrex.database.StaticPermissions import is_root_id
        from zephyrex.logic.BLL_Auth.team_authority import TeamAuthority

        if is_root_id(self.requester.id):
            return

        def administers_team() -> bool:
            return (
                team_id is not None
                and TeamAuthority(
                    self.requester.id, team_id, self.model_registry
                ).administers()
            )

        if revoking and user_id == self.requester.id:
            return
        if revoking and administers_team():
            return
        if user_id is not None and user_id != self.requester.id:
            raise HTTPException(
                status_code=403,
                detail="Cannot act on another user's API key",
            )
        if team_id is not None and not administers_team():
            raise HTTPException(
                status_code=403,
                detail="Only a team admin can manage the team's API keys",
            )

    def _assert_can_assign_role(self, role_id: Optional[str]) -> None:
        """Only ROOT_ID may bind a role to a key. A caller-chosen role would
        let any user mint a credential carrying a role they do not hold."""
        from zephyrex.database.StaticPermissions import is_root_id

        if role_id is not None and not is_root_id(self.requester.id):
            raise HTTPException(
                status_code=403,
                detail="Only root may assign a role to an API key",
            )

    def issue_key(
        self,
        name: str,
        user_id: Optional[str] = None,
        team_id: Optional[str] = None,
        role_id: Optional[str] = None,
        expires_at: Optional[datetime] = None,
        limited_to: Optional[str] = None,
    ) -> APIKeyIssueResponse:
        if user_id is None and team_id is None:
            user_id = self.requester.id
        self._assert_can_act_on(user_id, team_id)
        self._assert_can_assign_role(role_id)
        if limited_to is not None:
            self._check_limit(limited_to, user_id, team_id, role_id)
        # A key outlives the session that minted it: only a recent sign-in
        # (not another key, not a weeks-old session) may mint one.
        require_recent_authentication(
            self.requester.id, "issue an API key", self.model_registry
        )
        return self._mint_key(
            name=name,
            user_id=user_id,
            team_id=team_id,
            role_id=role_id,
            expires_at=expires_at,
            limited_to=limited_to,
        )

    def _check_limit(
        self,
        limited_to: str,
        user_id: Optional[str],
        team_id: Optional[str],
        role_id: Optional[str],
    ) -> None:
        """A limited key acts as its user on one record that user may change;
        a team or role would say nothing there. One answer for a record that
        isn't there and one the user can't change."""
        if user_id is None or team_id is not None or role_id is not None:
            raise field_error(
                ("body", "limited_to"), "A limited key is for a user alone"
            )
        if not may_limit_to(limited_to, user_id, self.model_registry):
            raise field_error(
                ("body", "limited_to"),
                "A key can't be limited to that: name a record you may change, "
                "as agent:<id>",
            )

    def _mint_key(
        self,
        name: str,
        user_id: Optional[str],
        team_id: Optional[str],
        role_id: Optional[str],
        expires_at: Optional[datetime],
        limited_to: Optional[str],
    ) -> APIKeyIssueResponse:
        """Generate and persist a key. Callers authorize before minting."""
        raw = secrets.token_urlsafe(32)
        key_hash = secret_digest(raw)
        record = self.DB.create(
            requester_id=self.requester.id,
            model_registry=self.model_registry,
            return_type="dto",
            override_dto=self.model_registry.apply(self.Model),
            name=name,
            key_hash=key_hash,
            user_id=user_id,
            team_id=team_id,
            role_id=role_id,
            expires_at=expires_at,
            limited_to=limited_to,
            is_revoked=False,
        )
        return APIKeyIssueResponse(
            id=record.id, name=name, key=raw, expires_at=expires_at
        )

    @custom_route(
        method="POST",
        path="/issue",
        step_up=True,
        input_model=APIKeyIssueRequest,
        output_model=APIKeyIssueResponse,
        authentication_type="jwt",
        openapi_tags=("API Keys",),
        summary="Issue a new API key (raw value returned exactly once)",
    )
    @rate_limit(DEFAULT_AUTH_RATE_LIMIT, scope="ip")
    def issue_route(self, body: APIKeyIssueRequest) -> APIKeyIssueResponse:
        return self.issue_key(
            name=body.name,
            user_id=body.user_id,
            team_id=body.team_id,
            role_id=body.role_id,
            expires_at=body.expires_at,
            limited_to=body.limited_to,
        )

    @custom_route(
        method="POST",
        path="/validate",
        input_model=APIKeyValidateRequest,
        output_model=APIKeyValidateResponse,
        authentication_type="none",
        openapi_tags=("API Keys",),
        summary="Validate an API key",
    )
    @rate_limit(DEFAULT_AUTH_RATE_LIMIT, scope="ip")
    def validate_route(self, body: APIKeyValidateRequest) -> APIKeyValidateResponse:
        record = self.validate_key(body.api_key)
        if record is None:
            return APIKeyValidateResponse(valid=False)
        return APIKeyValidateResponse(
            valid=True,
            user_id=record.user_id,
            team_id=record.team_id,
            role_id=record.role_id,
        )

    @custom_route(
        method="POST",
        path="/rotate",
        input_model=APIKeyRotateRequest,
        output_model=APIKeyIssueResponse,
        authentication_type="jwt",
        openapi_tags=("API Keys",),
        summary="Rotate an existing API key (issues a replacement, revokes the old)",
    )
    @rate_limit(DEFAULT_AUTH_RATE_LIMIT, scope="ip")
    def rotate_route(self, body: APIKeyRotateRequest) -> APIKeyIssueResponse:
        # The key is named in the body, not the path: an If-Match names the
        # key as the client read it, checked before it is replaced.
        check_route_record(self, body.key_id)
        return self.rotate_key(body.key_id)

    def validate_key(self, raw: str) -> Optional[APIKeyModel]:
        """Resolve ``raw`` to an active API key record, or return None."""
        return validate_api_key(raw, self.model_registry)

    def delete(self, id: str):
        """DELETE on this resource is soft-revoke, not hard-delete: API
        keys are bearer credentials that downstream services may have
        already cached, and the audit row must persist for forensic
        reasons. Authorization rides through ``revoke_key``."""
        self.revoke_key(id)

    def revoke_key(self, key_id: str) -> APIKeyModel:
        """Soft-revoke a key. Authorization: the requester must own the
        key (user_id), administer its team, or be ROOT_ID."""
        KeyDB = APIKeyModel.DB(self.model_registry.DB.manager.Base)
        existing = KeyDB.get(
            requester_id=env("ROOT_ID"),
            model_registry=self.model_registry,
            id=key_id,
            return_type="dto",
            override_dto=APIKeyModel,
        )
        if existing is None:
            raise HTTPException(status_code=404, detail="API key not found")
        self._assert_can_act_on(existing.user_id, existing.team_id, revoking=True)
        # Authorization is the ownership check above. The write runs as
        # ROOT_ID because a key root issued on a user's behalf is a
        # ROOT-created row, and its owner must still be able to revoke (and
        # therefore rotate) it.
        return KeyDB.update(  # type: ignore[no-any-return]
            requester_id=env("ROOT_ID"),
            model_registry=self.model_registry,
            id=key_id,
            new_properties={"is_revoked": True},
            return_type="dto",
            override_dto=APIKeyModel,
        )

    def rotate_key(self, key_id: str) -> APIKeyIssueResponse:
        """Issue a replacement key, revoke the old one. Atomic-from-the-
        client's-perspective: caller persists the new ``key`` value before
        the old one is no longer accepted (revoke runs after create)."""
        existing = APIKeyModel.DB(self.model_registry.DB.manager.Base).get(
            requester_id=env("ROOT_ID"),
            model_registry=self.model_registry,
            id=key_id,
            return_type="dto",
            override_dto=APIKeyModel,
        )
        if existing is None:
            raise HTTPException(status_code=404, detail="API key not found")
        self._assert_can_act_on(existing.user_id, existing.team_id)
        if existing.limited_to is not None:
            # As at issuance: the record may be gone since, or no longer theirs.
            self._check_limit(
                existing.limited_to,
                existing.user_id,
                existing.team_id,
                existing.role_id,
            )
        # The replacement carries the existing key's scope unchanged, so a
        # role that root bound at issuance survives an owner's rotation
        # without the owner being able to choose a role themselves. Minting
        # and revoking are one unit of work: a failed revoke leaves no
        # second live key behind.
        with self.model_registry.database_manager.unit_of_work():
            new = self._mint_key(
                name=existing.name,
                user_id=existing.user_id,
                team_id=existing.team_id,
                role_id=existing.role_id,
                expires_at=existing.expires_at,
                limited_to=existing.limited_to,
            )
            self.revoke_key(key_id)
        return new


APIKeyModel.Manager = APIKeyManager


def _owners_are_live(record: APIKeyModel, model_registry: Any) -> bool:
    """Whether what the key speaks for still stands: its user, undeleted
    and active; its team, undeleted; and, for a user's key on a team, that
    user's live membership of it. A ROOT read returns deleted rows
    too, so each read filters ``deleted_at`` itself."""
    root_id = env("ROOT_ID")
    base = model_registry.DB.manager.Base
    if record.user_id is not None:
        UserDB = UserModel.DB(base)
        users: List[UserModel] = (
            UserDB.list(
                requester_id=root_id,
                model_registry=model_registry,
                filters=[UserDB.id == record.user_id, UserDB.deleted_at.is_(None)],
                return_type="dto",
                override_dto=UserModel,
            )
            or []
        )
        if not users or users[0].active is False:
            return False
    if record.team_id is not None and record.user_id is not None:
        # A user's key on a team speaks for the team only while they belong
        # to it: a live membership (enabled, unexpired, undeleted) of a live
        # team. Leaving ends it at once, with no one needing to revoke it.
        from zephyrex.logic.BLL_Auth.team_authority import live_membership_role

        if live_membership_role(record.user_id, record.team_id, model_registry) is None:
            return False
    elif record.team_id is not None:
        TeamDB = TeamModel.DB(base)
        if not TeamDB.exists(
            requester_id=root_id,
            model_registry=model_registry,
            filters=[TeamDB.id == record.team_id, TeamDB.deleted_at.is_(None)],
        ):
            return False
    return True


# How fine ``last_used_at`` is: a use within this long of the last stamp
# writes nothing.
LAST_USED_RESOLUTION = timedelta(minutes=5)


def _stamp_due(last_used_at: Optional[datetime], now: datetime) -> bool:
    return (
        last_used_at is None or now - ensure_utc(last_used_at) >= LAST_USED_RESOLUTION
    )


def validate_api_key(
    raw: str, model_registry: Any, limited_to: Optional[str] = None
) -> Optional[APIKeyModel]:
    """Resolve ``raw`` to a live key record, or None: unrevoked, undeleted,
    unexpired, and speaking for a user and team that still stand (see
    ``_owners_are_live``). ``POST /validate`` answers relying services from
    this, so a deleted or disabled account's key must not pass here even
    though core's request auth re-checks the user itself.

    A key limited to one record is None too, unless ``limited_to`` names
    that very record (see ``LimitedKeys``); then only such a key passes.
    Whoever asks without knowing of limits is so never told a limited key
    is its user's.

    Stamps ``last_used_at`` on a match, at most once per
    ``LAST_USED_RESOLUTION``: the stamp says when a key was last used, to
    the minutes, and a write on every authenticated request was the price
    of a finer one. Constant-time comparison after a
    hash-indexed lookup defeats timing attacks even though the hash is the
    canonical lookup key.
    """
    if not raw:
        return None
    candidate_hash = secret_digest(raw)
    KeyDB = APIKeyModel.DB(model_registry.DB.manager.Base)
    rows: List[APIKeyModel] = (
        KeyDB.list(
            requester_id=env("ROOT_ID"),
            model_registry=model_registry,
            filters=[
                KeyDB.key_hash == candidate_hash,
                KeyDB.is_revoked == False,  # noqa: E712
                KeyDB.deleted_at.is_(None),
                (
                    KeyDB.limited_to.is_(None)
                    if limited_to is None
                    else KeyDB.limited_to == limited_to
                ),
            ],
            return_type="dto",
            override_dto=APIKeyModel,
        )
        or []
    )
    now = datetime.now(timezone.utc)
    for record in rows:
        if record.expires_at is not None and ensure_utc(record.expires_at) < now:
            continue
        if not _owners_are_live(record, model_registry):
            continue
        if record.key_hash is not None and hmac.compare_digest(
            record.key_hash, candidate_hash
        ):
            if _stamp_due(record.last_used_at, now):
                # Bookkeeping, not an edit: the key keeps its version, so a
                # page that read it before this use can still rotate it.
                KeyDB.touch(
                    requester_id=env("ROOT_ID"),
                    model_registry=model_registry,
                    id=record.id,
                    values={"last_used_at": now},
                )
            return record
    return None


def resolve_api_key_principal(raw: str, model_registry: Any) -> Optional[str]:
    """``resolve_api_key_principal_slot`` implementation.

    Returns the ``user_id`` a live issued key authenticates as. Team-only
    keys (no ``user_id``) authenticate no user and resolve to None.

    The hook is process-global while extensions are loaded per app, so an
    app whose registry does not bind ``APIKeyModel`` (the extension is not
    on its APP_EXTENSIONS) has no issued keys and resolves nothing.
    """
    if not model_registry.is_model_bound(APIKeyModel):
        return None
    record = validate_api_key(raw, model_registry)
    return record.user_id if record is not None else None


def resolve_limited_key(
    raw: str, limited_to: str, model_registry: Any
) -> Optional[str]:
    """``resolve_limited_key_slot`` implementation: the user a live key
    limited to exactly ``limited_to`` acts as."""
    if not model_registry.is_model_bound(APIKeyModel):
        return None
    record = validate_api_key(raw, model_registry, limited_to)
    return record.user_id if record is not None else None


def register_api_key_auth() -> None:
    """Wire issued-key authentication into core ``UserManager.auth``, and
    limited keys into the routes that take them."""
    register_api_key_hooks(resolve_principal=resolve_api_key_principal)
    resolve_limited_key_slot.register(resolve_limited_key)


# Registered at import time — the only registration path, as for the other
# core auth hook families (auth_session, auth_lockout, metadata, acl_rbac,
# auth_invitations): model discovery imports this module for every app that
# loads ``auth_api_keys``. ``resolve_api_key_principal`` resolves nothing for
# an app that did not bind ``APIKeyModel``.
register_api_key_auth()


# ---------------------------------------------------------------------------
# Merge participation
# ---------------------------------------------------------------------------


def _revoke_keys_of(user_id: str, model_registry: Any, **also: Any) -> None:
    """Revoke every unrevoked key ``user_id`` owns, writing ``also`` with
    the revocation. Safe to run twice."""
    root_id = env("ROOT_ID")
    KeyDB = APIKeyModel.DB(model_registry.DB.manager.Base)
    keys: List[APIKeyModel] = (
        KeyDB.list(
            requester_id=root_id,
            model_registry=model_registry,
            filters=[
                KeyDB.user_id == user_id,
                KeyDB.is_revoked == False,  # noqa: E712
            ],
            return_type="dto",
            override_dto=APIKeyModel,
        )
        or []
    )
    for key in keys:
        KeyDB.update(
            requester_id=root_id,
            model_registry=model_registry,
            id=key.id,
            new_properties={"is_revoked": True, **also},
        )


def _merge_handler(ctx) -> None:
    """Revoke (don't migrate) the target user's API keys.

    API keys are bearer credentials that may have been distributed to
    external systems. Migrating them onto the surviving account would
    silently extend access; revocation forces the operator to mint
    fresh keys and re-distribute, which is the correct security posture
    for a merge.
    """
    _revoke_keys_of(
        ctx.target_user_id,
        ctx.model_registry,
        last_used_at=datetime.now(timezone.utc),
    )


@on_account_deleted
def erase_api_keys(user_id: str, model_registry: Any) -> None:
    """A deleted account's keys are revoked, kept as the audit trail of
    what was issued (``delete`` on a key is revocation too), however the
    account was deleted (self, SCIM deprovisioning, admin tooling).
    ``validate_api_key`` refuses a deleted account's key in any case."""
    _revoke_keys_of(user_id, model_registry)


def register_merge_participation() -> None:
    try:
        from zephyrex.extensions.auth_merge.BLL_Auth_Merge import make_merge_registrar
    except ImportError:
        return
    make_merge_registrar("auth_api_keys", _merge_handler)()
