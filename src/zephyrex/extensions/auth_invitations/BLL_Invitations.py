# SPDX-License-Identifier: AGPL-3.0-or-later
"""Canonical invitation/invitee models and managers (Scope #4 — moved from core).

Owns:
- ``InvitationModel`` / ``InvitationManager`` — invitation entity + business logic.
- ``InviteeModel`` / ``InviteeManager`` — per-recipient tracking + acceptance flow.
- ``InvitationAcceptanceResponse`` — the fields of the patch route's answer
  (``InvitationAnswerResponse``: a decline has no ``user_team_id``).

Hooks registered with core when this module is imported so
``BLL_Auth.UserManager.register`` can validate and apply invitations without
importing this module directly.
"""

import re
import secrets
import string
from datetime import datetime, timezone
from typing import Any, ClassVar, Dict, List, Optional, Tuple, Type, Union
from urllib.parse import urlencode

from zephyrex.logic.AbstractLogicManager import child_manager
from zephyrex.lib.DateTimeUtils import ensure_utc

from fastapi import HTTPException, status
from pydantic import ConfigDict, Field, RootModel, model_validator
from sqlalchemy import and_, or_, select
from sqlalchemy import update as sa_update

from zephyrex.lib.CustomRoute import ExposeIn, custom_route
from zephyrex.lib.Environment import env
from zephyrex.lib.InboundSecurity import DEFAULT_AUTH_RATE_LIMIT, rate_limit
from zephyrex.lib.Logging import logger
from zephyrex.pydantic2.registry import BaseModel
from zephyrex.pydantic2.sqlalchemy.indexes import TableIndex
from zephyrex.pydantic2.fastapi import AuthType, RouterMixin
from zephyrex.logic.UserVisibility import require_visible_user
from zephyrex.logic.AbstractLogicManager import (
    AbstractBLLManager,
    ApplicationModel,
    DateSearchModel,
    ModelMeta,
    NumericalSearchModel,
    StringSearchModel,
    UpdateMixinModel,
)
from zephyrex.logic.BLL_Auth import (
    RoleModel,
    TeamManager,
    TeamModel,
    UserManager,
    UserModel,
    UserTeamManager,
)
from zephyrex.database.AbstractDatabaseEntity import current_reader
from zephyrex.logic.AbstractLogicManager.ownership import server_side
from zephyrex.pydantic2.registry_utils import register_row_redactor
from zephyrex.logic.BLL_Auth.team_authority import TeamAuthority
from zephyrex.lib.ValidationErrors import MISSING, field_error

# A generated code: 8 characters a person can read out (36^8, about 2.8e12),
# behind the accept and register rate limits. A code the caller chooses
# instead must be token-strong: it is accepted only when it matches
# CHOSEN_CODE_PATTERN, and no two live invitations share one.
GENERATED_CODE_LENGTH = 8
_GENERATED_CODE_ALPHABET = string.ascii_uppercase + string.digits
CHOSEN_CODE_PATTERN = re.compile(r"[A-Za-z0-9_-]{16,128}")
_CODE_ATTEMPTS = 5
LIVE_CODE_INDEX = "uq_invitations_live_code"
LIVE_CODE_PREDICATE = "code IS NOT NULL AND deleted_at IS NULL"


def _expired(expires_at: Optional[datetime]) -> bool:
    return expires_at is not None and ensure_utc(expires_at) < datetime.now(
        timezone.utc
    )


def _assert_unexpired(invitation: Any) -> None:
    if _expired(invitation.expires_at):
        raise HTTPException(status_code=410, detail="Invitation has expired")


_USES_SPENT = "Invitation has reached maximum usage limit"


def _assert_redeemable(invitation: Any, model_registry: Any) -> None:
    """410 when the invitation expired or its uses are spent. A check only:
    an acceptance takes its use with ``_take_use``, which is atomic."""
    _assert_unexpired(invitation)
    if (
        invitation.max_uses is not None
        and (invitation.uses or 0) >= invitation.max_uses
    ):
        raise HTTPException(status_code=410, detail=_USES_SPENT)


def _change_uses(
    invitation_id: str, model_registry: Any, step: int, *where: Any
) -> int:
    """``uses += step`` on the live invitation, in one conditional UPDATE
    committed at once; the rows it changed (0 or 1)."""
    InvitationDB = InvitationModel.DB(model_registry.DB.manager.Base)
    statement = (
        sa_update(InvitationDB)
        .where(
            InvitationDB.id == invitation_id, InvitationDB.deleted_at.is_(None), *where
        )
        .values(uses=InvitationDB.uses + step)
    )
    session = model_registry.DB.session()
    try:
        changed = session.execute(statement).rowcount
        session.commit()
    finally:
        session.close()
    return int(changed or 0)


def _take_use(invitation_id: str, model_registry: Any, *, limited: bool) -> None:
    """Count one acceptance of the invitation. ``limited`` (a redemption by
    code): only while ``uses < max_uses``, as one conditional UPDATE, so two
    redemptions of a last use cannot both pass a count and both win; 410
    when none is left. An acceptance addressed to the user counts without
    the limit, as it always has.

    Every caller takes the use inside the acceptance's unit of work, so a
    failed acceptance rolls its use back with the rest (and a redemption
    holds the invitation's row until it commits)."""
    InvitationDB = InvitationModel.DB(model_registry.DB.manager.Base)
    where = (
        [
            or_(
                InvitationDB.max_uses.is_(None),
                InvitationDB.uses < InvitationDB.max_uses,
            )
        ]
        if limited
        else []
    )
    if _change_uses(invitation_id, model_registry, 1, *where) != 1:
        raise HTTPException(status_code=410, detail=_USES_SPENT)


def _mark_use_taken(invitee_id: Any, model_registry: Any) -> None:
    """Record on the invitee row that its acceptance took one of the
    invitation's uses (``_take_use``), so deleting it gives that use back."""
    InviteeDB = InviteeModel.DB(model_registry.DB.manager.Base)
    session = model_registry.DB.session()
    try:
        session.execute(
            sa_update(InviteeDB)
            .where(InviteeDB.id == str(invitee_id))
            .values(took_use=True)
        )
        session.commit()
    finally:
        session.close()


def _return_use_of(invitee_id: str, model_registry: Any, deleted_by: str) -> None:
    """Give back the use a deleted acceptance took, exactly once: the row's
    ``took_use`` is cleared by one conditional UPDATE, and only the delete
    that clears it returns the use, in the same transaction. A row that
    never took one (an address only, a declined invitation), a second
    delete, or a delete after a restore returns nothing. Nor does the
    acceptance's own user deleting it: they keep the membership it gave, so
    freeing the use would let a code be redeemed past ``max_uses``."""
    InviteeDB = InviteeModel.DB(model_registry.DB.manager.Base)
    InvitationDB = InvitationModel.DB(model_registry.DB.manager.Base)
    session = model_registry.DB.session()
    try:
        # The row was just soft-deleted: the session's soft-delete filter
        # (``_soft_delete_criteria``, selects only) would hide it.
        row = session.execute(
            select(InviteeDB.invitation_id, InviteeDB.user_id)
            .where(InviteeDB.id == invitee_id, InviteeDB.took_use == True)
            .execution_options(include_deleted=True)
        ).first()
        if row is None or (row[1] is not None and str(row[1]) == str(deleted_by)):
            return
        cleared = session.execute(
            sa_update(InviteeDB)
            .where(InviteeDB.id == invitee_id, InviteeDB.took_use == True)
            .values(took_use=False)
        ).rowcount
        if cleared == 1:
            session.execute(
                sa_update(InvitationDB)
                .where(InvitationDB.id == row[0], InvitationDB.uses > 0)
                .values(uses=InvitationDB.uses - 1)
            )
        session.commit()
    finally:
        session.close()


def _live(model: Any, model_registry: Any, not_found: str, **match: Any) -> Any:
    """The unrevoked ``model`` row matching ``match``, else 404. Read as
    root, which would otherwise see revoked rows: the caller's right to act
    on it is checked by the caller (a code in hand, a matching email)."""
    db_cls = model.DB(model_registry.DB.manager.Base)
    row = db_cls.get(
        requester_id=env("ROOT_ID"),
        model_registry=model_registry,
        filters=[db_cls.deleted_at.is_(None)],
        allow_nonexistent=True,
        return_type="dto",
        override_dto=model,
        **match,
    )
    if row is None:
        raise HTTPException(status_code=404, detail=not_found)
    return row


def _invitation_by_code(code: str, model_registry: Any) -> "InvitationModel":
    invitation: InvitationModel = _live(
        InvitationModel, model_registry, "Invalid invitation code", code=code
    )
    return invitation


def _proved_address(user_id: Any, email: Optional[str], model_registry: Any) -> Any:
    """``email`` as invitee rows store it, when it is the account
    ``user_id``'s current email and proved its owner's (#94,
    ``users.email_verified_at``): an address row for it, naming no account,
    is addressed to the account as a row naming it is. None otherwise: an
    unproved email claims nothing, and a proof is lost when the email
    changes."""
    from zephyrex.logic.BLL_Auth.email_verified import email_is_verified_for

    if not user_id or not email:
        return None
    if not email_is_verified_for(str(user_id), email, model_registry):
        return None
    return email.lower().strip()


def _grant_membership(
    *,
    user_id: str,
    team_id: str,
    role_id: str,
    model_registry: Any,
    direct: bool = True,
) -> str:
    """Put the user on the team with the invited role, re-enabling an
    existing membership; returns the membership id. Acts as root: issuing the
    invitation was the authorized grant (InvitationManager._assert_may_grant).

    Only an invitation addressed to the user (``direct``: an invitee row for
    them, or one they answer by their email) sets an existing member's role.
    A code anyone holding it may redeem admits newcomers at its role, but an
    existing member who redeems one keeps the role they have: a member who
    came by an admin invitation's code must not promote themselves with it,
    nor an admin demote themselves by a member code."""
    user_team_manager = UserTeamManager.as_root(model_registry, target_id=user_id)
    existing = user_team_manager.list(user_id=user_id, team_id=team_id)
    if existing:
        if direct:
            user_team_manager.update(id=existing[0].id, role_id=role_id, enabled=True)
        else:
            user_team_manager.update(id=existing[0].id, enabled=True)
        return str(existing[0].id)
    created = user_team_manager.create(
        user_id=user_id, team_id=team_id, role_id=role_id, enabled=True
    )
    return str(created.id)


class InvitationModel(
    ApplicationModel.Optional,
    UpdateMixinModel.Optional,
    UserModel.Reference.Optional,
    TeamModel.Reference.Optional,
    RoleModel.Reference.Optional,
    metaclass=ModelMeta,
):
    Manager: ClassVar[Type["InvitationManager"]] = None  # type: ignore[assignment]
    code: Optional[str] = Field(None, description="Invitation code")
    max_uses: Optional[int] = Field(None, description="Maximum number of uses allowed")
    expires_at: Optional[datetime] = Field(None, description="Expiration date/time")
    uses: int = Field(
        0,
        description="Set by the server: how many times it was accepted",
    )

    table_comment: ClassVar[str] = (
        "Invitations to join teams, can be direct or via invitation code"
    )
    # A code admits whoever presents it: one live invitation per code
    # (migration 003_auth_invitations_unique_live_codes).
    table_indexes: ClassVar[Tuple[TableIndex, ...]] = (
        TableIndex(LIVE_CODE_INDEX, ("code",), unique=True, where=LIVE_CODE_PREDICATE),
    )

    class Create(
        BaseModel,
        TeamModel.Reference.ID.Optional,
        RoleModel.Reference.ID.Optional,
        UserModel.Reference.ID.Optional,
    ):
        code: Optional[str] = Field(
            None, description="Invitation code (auto-generated if not provided)"
        )
        max_uses: Optional[int] = Field(
            None, description="Maximum number of uses allowed"
        )
        expires_at: Optional[datetime] = Field(None, description="Expiration date/time")
        email: Optional[Union[str, List[str]]] = Field(
            None, description="Email address(es) of the invitee(s) (if known)"
        )

        @model_validator(mode="after")
        def validate_team_role_combination(self):
            has_team = self.team_id is not None
            has_role = self.role_id is not None
            team_explicitly_set = "team_id" in self.model_fields_set
            role_explicitly_set = "role_id" in self.model_fields_set
            if (
                team_explicitly_set
                and role_explicitly_set
                and not has_team
                and not has_role
            ):
                raise HTTPException(
                    status_code=422,
                    detail="team_id and role_id cannot both be explicitly set to null",
                )
            if has_team != has_role:
                raise HTTPException(
                    status_code=422,
                    detail="team_id and role_id must both be provided together, or both be null for app-level invitations",
                )
            return self

    class Patch(BaseModel):
        invitation_code: Optional[str] = Field(
            None, description="Invitation code to accept"
        )
        invitee_id: Optional[str] = Field(
            None,
            description="ID of an invitee record naming your account (a direct "
            "invitation). An invitation sent to an email address is answered "
            "with its code instead: an account whose email matches is not "
            "taken to be the invitee, and the record is not found for it.",
        )
        action: Optional[str] = Field(
            None, description="Action to perform (e.g., 'accept', 'decline')"
        )

        @model_validator(mode="after")
        def validate_acceptance_method(self):
            methods_provided = sum(
                [self.invitation_code is not None, self.invitee_id is not None]
            )
            if methods_provided != 1:
                raise field_error(
                    ("body",),
                    "Exactly one of invitation_code or invitee_id must be provided",
                )
            return self

    class Accept(BaseModel):
        invitation_code: Optional[str] = Field(
            None, description="Invitation code to accept"
        )
        invitee_id: Optional[str] = Field(
            None,
            description="ID of an invitee record naming your account (a direct "
            "invitation). An invitation sent to an email address is answered "
            "with its code instead: an account whose email matches is not "
            "taken to be the invitee, and the record is not found for it.",
        )
        action: Optional[str] = Field(
            None, description="Action to perform (e.g., 'accept', 'decline')"
        )

        @model_validator(mode="after")
        def validate_acceptance_method(self):
            methods_provided = sum(
                [self.invitation_code is not None, self.invitee_id is not None]
            )
            if methods_provided != 1:
                raise field_error(
                    ("body",),
                    "Exactly one of invitation_code or invitee_id must be provided",
                )
            return self

    class Update(BaseModel, RoleModel.Reference.ID.Optional):
        code: Optional[str] = Field(None, description="Invitation code")
        max_uses: Optional[int] = Field(
            None, description="Maximum number of uses allowed"
        )
        expires_at: Optional[datetime] = Field(None, description="Expiration date/time")

    class Search(
        ApplicationModel.Search,
        TeamModel.Reference.ID.Search,
        RoleModel.Reference.ID.Search,
    ):
        code: Optional[StringSearchModel] = None
        user_id: Optional[StringSearchModel] = None
        max_uses: Optional[NumericalSearchModel] = None
        expires_at: Optional[DateSearchModel] = None


class InvitationAcceptanceResponse(BaseModel):
    """Response model for invitation acceptance."""

    success: bool = Field(
        ..., description="Whether the invitation was accepted successfully"
    )
    message: str = Field(..., description="Success or error message")
    team_id: Optional[str] = Field(None, description="ID of the team joined")
    role_id: Optional[str] = Field(None, description="ID of the role assigned")
    user_team_id: Optional[str] = Field(
        None, description="ID of the user-team relationship created"
    )


class InvitationAnswerRequest(BaseModel):
    """PATCH /v1/invitation/{id}: ``invitation`` holds ``invitation_code``
    or ``invitee_id``, and ``action`` ("accept", the default, or
    "decline")."""

    model_config = ConfigDict(extra="allow")
    invitation: Optional[Dict[str, Any]] = Field(
        None, description="invitation_code or invitee_id, and action"
    )


class InvitationAnswerResponse(RootModel[Dict[str, Any]]):
    """success, message, team_id and role_id; an acceptance adds
    user_team_id (see InvitationAcceptanceResponse for each field)."""


class InvitationManager(AbstractBLLManager, RouterMixin):
    # A cached invitation would be served to every reader alike, but its
    # code is per reader (_invitation_code_for_reader).
    _cache_disabled: ClassVar[bool] = True
    _model = InvitationModel

    prefix: ClassVar[Optional[str]] = "/v1/invitation"
    tags: ClassVar[Optional[List[str]]] = ["Team Management"]
    auth_type: ClassVar[AuthType] = AuthType.JWT
    auth_dependency: ClassVar[Optional[str]] = "get_invitation_manager"
    # Who an invitation went to and whether each accepted or declined:
    # GET /v1/invitation/{invitation_id}/invitee.
    nested_resources: ClassVar[Dict[str, Any]] = {
        "invitee": {
            "child_resource_name": "invitee",
            "manager_property": "invitees",
            "child_manager_class": lambda: InviteeManager,
            "routes_to_register": ["list"],
        },
    }

    def __init__(
        self,
        requester_id: str,
        target_id: Optional[str] = None,
        target_team_id: Optional[str] = None,
        model_registry: Optional[Any] = None,
        parent: Optional[Any] = None,
    ):
        super().__init__(
            requester_id=requester_id,
            target_id=target_id,
            target_team_id=target_team_id,
            model_registry=model_registry,
            parent=parent,
        )

    invitees = child_manager(lambda: InviteeManager, target_id=None, parent=True)

    def create_validation(self, entity):
        if entity.team_id and not entity.role_id:
            raise field_error(
                ("body", "role_id"),
                "team_id and role_id must both be provided",
                MISSING,
            )
        if entity.role_id and not entity.team_id:
            raise field_error(
                ("body", "role_id"),
                "team_id and role_id must both be provided",
                MISSING,
            )
        if entity.team_id:
            team = TeamModel.DB(self.model_registry.DB.manager.Base).get(
                requester_id=env("ROOT_ID"),
                model_registry=self.model_registry,
                id=entity.team_id,
            )
            if not team:
                raise HTTPException(status_code=404, detail="Team not found")
        if entity.role_id:
            role = RoleModel.DB(self.model_registry.DB.manager.Base).get(
                requester_id=env("ROOT_ID"),
                model_registry=self.model_registry,
                id=entity.role_id,
            )
            if not role:
                raise HTTPException(status_code=404, detail="Role not found")
        if entity.team_id and entity.role_id:
            self._assert_may_grant(entity.team_id, entity.role_id)
        if entity.user_id:
            # ``create`` resolves a single direct invitee before writing; a
            # batch (``entities=[…]``) reaches each one only here.
            require_visible_user(self.model_registry, self.requester.id, entity.user_id)

    def update(self, id: str, **kwargs: Any) -> Any:
        if kwargs.get("role_id"):
            self._assert_may_grant(self.get(id=id).team_id, kwargs["role_id"])
        if kwargs.get("code"):
            self._assert_code_claimable(kwargs["code"], invitation_id=id)
        return super().update(id, **kwargs)

    def _generated_code(self) -> str:
        """A fresh server-chosen code no live invitation holds."""
        for _ in range(_CODE_ATTEMPTS):
            code = "".join(
                secrets.choice(_GENERATED_CODE_ALPHABET)
                for _ in range(GENERATED_CODE_LENGTH)
            )
            if not self._code_taken(code):
                return code
        raise HTTPException(
            status_code=503, detail="Could not allocate an invitation code"
        )

    def _code_taken(self, code: str, invitation_id: Optional[str] = None) -> bool:
        """Whether a live invitation other than ``invitation_id`` holds
        ``code``. Read as ROOT: a code is unique across every team."""
        InvitationDB = InvitationModel.DB(self.model_registry.DB.manager.Base)
        filters = [InvitationDB.code == code]
        if invitation_id is not None:
            filters.append(InvitationDB.id != invitation_id)
        return bool(
            InvitationDB.exists(
                requester_id=env("ROOT_ID"),
                model_registry=self.model_registry,
                filters=filters,
            )
        )

    def _assert_code_claimable(
        self, code: str, invitation_id: Optional[str] = None
    ) -> None:
        """A caller-chosen code admits whoever presents it, so it must be as
        hard to guess as a token (``CHOSEN_CODE_PATTERN``: 16-128 URL-safe
        characters), and no other live invitation may hold it (a shared code
        named whichever invitation the lookup happened to find)."""
        if not CHOSEN_CODE_PATTERN.fullmatch(code):
            raise HTTPException(
                status_code=422,
                detail=(
                    "An invitation code you choose is 16-128 characters of "
                    "A-Z, a-z, 0-9, '-' and '_'; omit it to have one generated"
                ),
            )
        if self._code_taken(code, invitation_id):
            raise HTTPException(
                status_code=409, detail="Another invitation already uses this code"
            )

    def _assert_may_grant(self, team_id: Optional[str], role_id: str) -> None:
        """A team invitation grants membership to whoever accepts it, so it
        is a grant of ``role_id`` in that team (see TeamAuthority)."""
        if team_id:
            TeamAuthority(
                self.requester.id, team_id, self.model_registry
            ).assert_may_grant(role_id)

    def create(self, **kwargs):
        has_team_role = kwargs.get("team_id") and kwargs.get("role_id")
        if has_team_role and not kwargs.get("code"):
            kwargs["code"] = self._generated_code()
        elif has_team_role:
            self._assert_code_claimable(kwargs["code"])
        elif not has_team_role:
            kwargs.pop("code", None)

        existing_invitations = self.list(
            team_id=kwargs.get("team_id"),
            role_id=kwargs.get("role_id"),
            deleted_at=None,
        )

        if "email" in kwargs:
            if not has_team_role and not kwargs.get("user_id"):
                _refuse_unanswerable()
            email = kwargs.pop("email")
            if not email:
                raise field_error(("body", "email"), "empty", MISSING)
            emails = [email] if isinstance(email, str) else email

            # Fetch every existing invitee across all matching invitations in
            # ONE query (was N+1: one list() per existing invitation) and hold
            # them in a set for O(1) membership (was an O(emails x invitees)
            # scan of a list). Membership is compared against the stored invitee
            # email exactly as before.
            existing_invitees: set[str] = set()
            if existing_invitations:
                InviteeDB = self.invitees.DB
                invitation_ids = [inv.id for inv in existing_invitations]
                existing_invitee_rows = self.invitees.list(
                    filters=[InviteeDB.invitation_id.in_(invitation_ids)],
                    deleted_at=None,
                    declined_at=None,
                )
                existing_invitees = {row.email for row in existing_invitee_rows}

            # Drop already-invited emails, keeping the rest. Build a NEW list
            # rather than mutating the one being iterated: the previous
            # ``for em in emails: ... emails.remove(em)`` both skipped entries
            # (mutation during iteration) and could raise ValueError, because it
            # removed the lowercased form that need not be present in ``emails``.
            emails = [
                normalized
                for normalized in (em.lower().strip() for em in emails)
                if normalized not in existing_invitees
            ]

            if not emails:
                raise HTTPException(status_code=400, detail="already invited")

            invitation = super().create(**kwargs)
            for em in emails:
                self._add_invitee(invitation, em)
            return invitation

        user = None
        user_id = kwargs.get("user_id")
        if user_id:
            user = self._visible_user(user_id)
            for invitation in existing_invitations:
                if user_id == invitation.user_id:
                    raise HTTPException(
                        status_code=400, detail=f"user {user_id} already invited"
                    )

        invitation = super().create(**kwargs)
        if user is not None:
            # The row the invited user answers with (PATCH takes an invitee
            # id or a code, and a direct invitation may have no code).
            self._add_invitee(invitation, user.email, user_id=user.id)
            invitation.user = user
        return invitation

    def _visible_user(self, user_id: str) -> Any:
        """The user a direct invitation names, if the inviter can see them:
        a user they cannot see (no shared live team hierarchy, no explicit
        grant; ROOT and SYSTEM see everyone) is a 404, as a missing one is
        (``require_visible_user``), so a known id never reveals a
        stranger's email through the invitee row. An invitation by email
        names no account and is not held to this."""
        require_visible_user(self.model_registry, self.requester.id, user_id)
        return UserManager(
            requester_id=self.requester.id, model_registry=self.model_registry
        ).get(id=user_id)

    @staticmethod
    def generate_invitation_link(code: str, email: Optional[str] = None) -> str:
        """The join link for ``code``, addressed to ``email`` when given.
        Both are query values, encoded (an email may hold ``+`` or ``&``)."""
        query = {"code": code, **({"email": email} if email else {})}
        return f"{env('APP_URI')}/join?{urlencode(query)}"

    def add_invitee(self, invitation_id: str, email: str) -> Dict[str, Any]:
        if not invitation_id:
            raise HTTPException(status_code=404, detail="Invitation not found")
        invitation = self.get(id=invitation_id)
        if not invitation.code:
            _refuse_unanswerable()
        return self._add_invitee(invitation, email)

    def _add_invitee(
        self, invitation: Any, email: str, user_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """Address ``invitation`` to ``email`` and send it. Takes the
        invitation itself so ``create`` need not re-read what it just wrote
        (a creator may not be able to read a team's invitations).

        The row names an account only when the inviter chose that account
        (``user_id``, a direct invitation). An account whose email matches
        the address is not bound here: an unproved email would make whoever
        registered the address first the invitee. An address row is
        redeemed by the code sent to it, or answered by the account that
        has proved the address its own (``_proved_address``), when it
        answers."""
        invitation_id = invitation.id
        invitee = self.invitees.create(
            invitation_id=invitation_id,
            email=email.lower().strip(),
            user_id=user_id,
        )

        invitation_link = None
        if invitation.code:
            invitation_link = self.generate_invitation_link(invitation.code)

        if invitation.team_id not in (None, ""):
            with TeamManager(
                requester_id=self.requester.id,
                target_id=invitation.team_id,
                model_registry=self.model_registry,
            ) as team_manager:
                team = team_manager.get(id=invitation.team_id)
                invitation.team = team

        if invitee.invitation is None:
            invitee.invitation = invitation

        try:
            from zephyrex.extensions.email.BLL_EMail import (
                send_invitation_email_hook,
            )

            send_invitation_email_hook(manager=self, entity=invitee)
        except Exception as e:
            logger.error(
                f"Failed to send invitation email for invitation {invitation.id}: {str(e)}"
            )

        return {
            "invitation_id": invitation_id,
            "invitation_code": invitation.code,
            "invitation_link": invitation_link,
            "user_id": user_id,
            "email": email.lower().strip(),
        }

    def get(
        self,
        include: Optional[Union[List[str], str]] = None,
        fields: Optional[Union[List[str], str]] = None,
        **kwargs,
    ) -> Any:
        fields = self.validate_fields(fields)
        invitation = self.DB.get(
            requester_id=self.requester.id,
            fields=fields,
            model_registry=self.model_registry,
            return_type="dto" if not fields else "dict",
            override_dto=self.Model if not fields else None,
            include=self._include_paths(include),
            **kwargs,
        )
        if invitation is None:
            invitation_id = kwargs.get("id") or kwargs.get("invitation_id") or "unknown"
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Invitation with ID '{invitation_id}' not found",
            )
        return invitation

    def accept_invitation_unified(
        self, accept_data: "InvitationModel.Accept", user_id: str
    ) -> Dict[str, Any]:
        patch_data = InvitationModel.Patch(**accept_data.model_dump())
        return self.patch_invitation_unified(patch_data, user_id)

    def patch_invitation_unified(
        self, patch_data: "InvitationModel.Patch", user_id: str
    ) -> Dict[str, Any]:
        if patch_data.invitation_code:
            try:
                if patch_data.action and patch_data.action.lower() == "decline":
                    result = self.invitees.decline_invitation(
                        patch_data.invitation_code
                    )
                    return {
                        "success": True,
                        "message": "Invitation declined successfully via code",
                        "team_id": result.get("team_id"),
                        "role_id": result.get("role_id"),
                    }
                else:
                    result = self.invitees.accept_invitation(
                        patch_data.invitation_code, user_id
                    )
                    return {
                        "success": True,
                        "message": "Invitation accepted successfully via code",
                        "team_id": result.get("team_id"),
                        "role_id": result.get("role_id"),
                        "user_team_id": result.get("user_team_id"),
                    }
            except HTTPException:
                raise
            except Exception as e:
                raise HTTPException(
                    status_code=404, detail=f"Failed to accept invitation: {str(e)}"
                )

        elif patch_data.invitee_id:
            try:
                # A row naming the caller's account is what entitles them to
                # answer by its id, or an address row for the email they
                # have proved theirs (#94). An unproved matching email is
                # not: such an address row is answered with the code that
                # was sent to the address. A row not addressed to the caller
                # is not found, as for any row they cannot see.
                invitee = _live(
                    InviteeModel,
                    self.model_registry,
                    "Invitation not found",
                    id=patch_data.invitee_id,
                )
                if str(invitee.user_id or "") != str(user_id) and not (
                    invitee.user_id is None
                    and _proved_address(user_id, invitee.email, self.model_registry)
                ):
                    raise HTTPException(status_code=404, detail="Invitation not found")
                if invitee.accepted_at:
                    raise HTTPException(
                        status_code=409, detail="Invitation already accepted"
                    )
                if invitee.declined_at:
                    raise HTTPException(
                        status_code=409, detail="Invitation was previously declined"
                    )
                invitation = _live(
                    InvitationModel,
                    self.model_registry,
                    "Invitation not found",
                    id=invitee.invitation_id,
                )
                _assert_unexpired(invitation)
                answer = InviteeManager.as_root(self.model_registry)

                if patch_data.action and patch_data.action.lower() == "decline":
                    answer.update(
                        id=invitee.id,
                        declined_at=datetime.now(timezone.utc),
                        user_id=user_id,
                    )
                    return {
                        "success": True,
                        "message": "Invitation declined successfully via invitee ID",
                        "team_id": invitation.team_id,
                        "role_id": invitation.role_id,
                    }

                # The use, the acceptance and the membership are one unit of
                # work: a failure anywhere rolls all three back.
                with self.model_registry.database_manager.unit_of_work():
                    _take_use(invitation.id, self.model_registry, limited=False)
                    answer.update(
                        id=invitee.id,
                        accepted_at=datetime.now(timezone.utc),
                        user_id=user_id,
                    )
                    _mark_use_taken(invitee.id, self.model_registry)

                    user_team_id = None
                    if invitation.team_id and invitation.role_id:
                        user_team_id = _grant_membership(
                            user_id=user_id,
                            team_id=invitation.team_id,
                            role_id=invitation.role_id,
                            model_registry=self.model_registry,
                        )

                return {
                    "success": True,
                    "message": "Invitation accepted successfully via invitee ID",
                    "team_id": invitation.team_id,
                    "role_id": invitation.role_id,
                    "user_team_id": user_team_id,
                }
            except HTTPException:
                raise
            except Exception as e:
                raise HTTPException(
                    status_code=500, detail=f"Failed to accept invitation: {str(e)}"
                )

        else:
            raise field_error(
                ("body",),
                "Exactly one of invitation_code or invitee_id must be provided",
            )

    def accept_invitation(self, code: str, user_id: str) -> Dict[str, Any]:
        return self.invitees.accept_invitation(code, user_id)

    # Accepting with a code admits whoever holds it: guesses are limited as
    # a sign-in's are.
    # The answer keeps the shape it had as a custom_routes entry: a decline
    # carries no user_team_id key (EXT_Invitations_test pins both).
    @custom_route(
        method="PATCH",
        path="/{id}",
        input_model=InvitationAnswerRequest,
        output_model=InvitationAnswerResponse,
        authentication_type="jwt",
        expose_in=(ExposeIn.REST,),
        plain_error_detail=True,
        summary="Accept invitation",
        description="Accept or decline an invitation via code or invitee_id.",
    )
    @rate_limit(DEFAULT_AUTH_RATE_LIMIT, scope="ip")
    def patch_invitation_endpoint(
        self, id: str, body: Union[BaseModel, Dict[str, Any]]
    ) -> Dict[str, Any]:
        fields = body.model_dump() if isinstance(body, BaseModel) else dict(body)
        patch_data = fields.get("invitation")
        if not patch_data:
            raise field_error(
                ("body", "invitation"), "Missing invitation data", MISSING
            )
        patch_model = InvitationModel.Patch(**patch_data)
        # The code or invitee must belong to the invitation in the path.
        if self._invitation_id_for(patch_model) != id:
            raise HTTPException(status_code=404, detail="Invitation not found")
        return self.patch_invitation_unified(patch_model, self.requester.id)

    def _invitation_id_for(self, patch_data: "InvitationModel.Patch") -> str:
        if patch_data.invitation_code:
            return str(
                _invitation_by_code(patch_data.invitation_code, self.model_registry).id
            )
        invitee = _live(
            InviteeModel,
            self.model_registry,
            "Invitation not found",
            id=patch_data.invitee_id,
        )
        return str(invitee.invitation_id)


class InviteeModel(
    ApplicationModel.Optional,
    UpdateMixinModel.Optional,
    UserModel.Reference.Optional,
    InvitationModel.Reference,
    metaclass=ModelMeta,
):
    Manager: ClassVar[Type["InviteeManager"]] = None  # type: ignore[assignment]
    email: str = Field(..., description="Email of the invitee")
    declined_at: Optional[datetime] = Field(
        None, description="When the invitation was declined"
    )
    accepted_at: Optional[datetime] = Field(
        None, description="When the invitation was accepted"
    )
    took_use: bool = Field(
        False,
        description="Set by the server: this acceptance took one of the invitation's uses",
    )

    table_comment: ClassVar[str] = "Tracks specific individuals invited to join a team"

    class Create(
        BaseModel, InvitationModel.Reference.ID, UserModel.Reference.ID.Optional
    ):
        email: str = Field(..., description="Email of the invitee")
        declined_at: Optional[datetime] = Field(None)
        accepted_at: Optional[datetime] = Field(None)

    class Update(BaseModel, UserModel.Reference.ID.Optional):
        declined_at: Optional[datetime] = Field(None)
        accepted_at: Optional[datetime] = Field(None)

    class Search(
        ApplicationModel.Search,
        InvitationModel.Reference.ID.Search,
        UserModel.Reference.ID.Search,
    ):
        email: Optional[StringSearchModel] = None
        declined_at: Optional[DateSearchModel] = Field(None)
        accepted_at: Optional[DateSearchModel] = Field(None)


class InviteeManager(AbstractBLLManager):
    _model = InviteeModel

    def delete(self, id: str) -> None:
        """Delete the row; an acceptance that took a use gives it back."""
        super().delete(id)
        _return_use_of(str(id), self.model_registry, str(self.requester.id))

    def create_validation(self, entity):
        if "@" not in entity.email:
            raise field_error(("body", "email"), "Invalid email format")
        InviteeDB = InviteeModel.DB(self.model_registry.DB.manager.Base)
        # An address is invited once. A row naming an account (an
        # acceptance, a direct invitation) is that account's own: it stands
        # beside a row for the same address, which an unverified email does
        # not let the account claim, and is refused only beside another row
        # of the same account.
        user_id = getattr(entity, "user_id", None)
        existing = InviteeDB.exists(
            requester_id=env("ROOT_ID"),
            model_registry=self.model_registry,
            invitation_id=entity.invitation_id,
            email=entity.email.lower().strip(),
            filters=[InviteeDB.user_id == str(user_id)] if user_id else [],
        )
        if existing:
            raise HTTPException(
                status_code=400, detail="This email has already been invited"
            )

    def accept_invitation_by_email(self, code: str, email: str) -> Dict[str, Any]:
        invitation = _invitation_by_code(code, self.model_registry)
        _assert_redeemable(invitation, self.model_registry)

        existing_invitees = InviteeModel.DB(self.model_registry.DB.manager.Base).list(
            requester_id=env("ROOT_ID"),
            model_registry=self.model_registry,
            invitation_id=invitation.id,
            email=email.lower().strip(),
            override_dto=InviteeModel,
            return_type="dto",
        )
        if not existing_invitees:
            self.create(
                invitation_id=invitation.id,
                email=email.lower().strip(),
                user_id=None,
            )

        return {
            "invitation_id": invitation.id,
            "team_id": invitation.team_id,
            "role_id": invitation.role_id,
            "code": invitation.code,
        }

    def decline_invitation(self, code: str) -> Dict[str, Any]:
        invitation = _invitation_by_code(code, self.model_registry)
        _assert_unexpired(invitation)
        user = UserModel.DB(self.model_registry.DB.manager.Base).get(
            requester_id=env("ROOT_ID"),
            model_registry=self.model_registry,
            id=self.requester.id,
            return_type="dto",
            override_dto=UserModel,
        )
        if not user:
            raise HTTPException(status_code=404, detail="User not found")

        inviteeDB = InviteeModel.DB(self.model_registry.DB.manager.Base)
        # Their own row, or the address row for an email they have proved
        # theirs (#94); an unproved email answers nothing.
        addressed = inviteeDB.user_id == str(user.id)
        proved = _proved_address(user.id, user.email, self.model_registry)
        if proved:
            addressed = or_(
                addressed,
                and_(inviteeDB.email == proved, inviteeDB.user_id.is_(None)),
            )
        invitees = inviteeDB.list(
            requester_id=env("ROOT_ID"),
            model_registry=self.model_registry,
            invitation_id=invitation.id,
            override_dto=InviteeModel,
            return_type="dto",
            filters=[
                addressed,
                inviteeDB.accepted_at.is_(None),
                inviteeDB.declined_at.is_(None),
            ],
        )
        # A row naming them before an address row.
        invitees.sort(key=lambda row: row.user_id is None)
        if invitees:
            invitee = invitees[0]
            # Their row, now naming them; it is the team's to edit.
            InviteeManager.as_root(self.model_registry).update(
                id=invitee.id,
                declined_at=datetime.now(timezone.utc),
                user_id=self.requester.id,
            )

        return {
            "success": True,
            "team_id": invitation.team_id,
            "role_id": invitation.role_id,
            "message": "Invitation declined successfully",
        }

    def accept_invitation(self, code: str, user_id: str) -> Dict[str, Any]:
        invitation = _invitation_by_code(code, self.model_registry)
        _assert_unexpired(invitation)
        # Only team invitations carry a code (see InvitationManager.create).
        if not (invitation.team_id and invitation.role_id):
            raise HTTPException(
                status_code=409, detail="Invitation grants no team membership"
            )
        # The use, the acceptance and the membership are one unit of work:
        # a failure anywhere rolls all three back.
        with self.model_registry.database_manager.unit_of_work():
            _take_use(str(invitation.id), self.model_registry, limited=True)
            return self._accept_with_use(invitation, user_id)

    def _accept_with_use(self, invitation: Any, user_id: str) -> Dict[str, Any]:
        """``accept_invitation`` once its use is taken."""
        user = UserModel.DB(self.model_registry.DB.manager.Base).get(
            requester_id=env("ROOT_ID"),
            model_registry=self.model_registry,
            id=user_id,
            return_type="dto",
            override_dto=UserModel,
        )
        if not user:
            raise HTTPException(status_code=404, detail="User not found")

        InviteeDB = InviteeModel.DB(self.model_registry.DB.manager.Base)
        for_email: List[Any] = InviteeDB.list(
            requester_id=env("ROOT_ID"),
            model_registry=self.model_registry,
            invitation_id=invitation.id,
            email=user.email,
            override_dto=InviteeModel,
            return_type="dto",
        )
        # Addressed to them by a row naming their user, or, once they have
        # proved the email theirs (#94), by the address's unanswered row,
        # which they take. An unproved email proves nothing: the address's
        # row is left as it is. The code admits them either way, and the
        # acceptance is then a row of their own, which records the use.
        invitees = [r for r in for_email if str(r.user_id or "") == str(user_id)]
        if not invitees and _proved_address(user_id, user.email, self.model_registry):
            invitees = [
                r
                for r in for_email
                if r.user_id is None and not (r.accepted_at or r.declined_at)
            ]
        if invitees:
            InviteeManager.as_root(self.model_registry).update(
                id=invitees[0].id,
                accepted_at=datetime.now(timezone.utc),
                user_id=user_id,
            )
            _mark_use_taken(invitees[0].id, self.model_registry)
        else:
            # Written as the server's, like every other acceptance: the
            # acceptor reads it (its user_id) but cannot delete it.
            accepted = InviteeManager.as_root(self.model_registry).create(
                invitation_id=invitation.id,
                email=user.email,
                accepted_at=datetime.now(timezone.utc),
                user_id=user_id,
            )
            _mark_use_taken(accepted.id, self.model_registry)

        user_team_id = _grant_membership(
            user_id=user_id,
            team_id=invitation.team_id,
            role_id=invitation.role_id,
            model_registry=self.model_registry,
            # An invitee row naming the user: addressed to them.
            direct=bool(invitees) or str(invitation.user_id or "") == str(user_id),
        )
        return {
            "success": True,
            "team_id": invitation.team_id,
            "role_id": invitation.role_id,
            "user_team_id": user_team_id,
        }


NO_SUCH_INVITATION = "Invitation not found"


def _not_found() -> HTTPException:
    """The one answer for a code that answers nothing: unknown, expired,
    used up, revoked, or not a team invitation. A code is a bearer secret,
    so which of these it is stays unsaid."""
    return HTTPException(status_code=404, detail=NO_SUCH_INVITATION)


def _is_live_member(user_id: str, team_id: str, model_registry: Any) -> bool:
    from zephyrex.database.StaticPermissions import _live_membership_in

    session = model_registry.DB.session()
    try:
        return bool(
            session.query(
                _live_membership_in(
                    str(team_id), str(user_id), model_registry.DB.manager.Base
                )
            ).scalar()
        )
    finally:
        session.close()


def _answer_by_code(
    user_id: str, code: str, action: str, model_registry: Any
) -> Dict[str, Any]:
    """POST /v1/user/invitation/answer for ``user_id`` (see
    ``UserManager.answer_invitation_by_code``, which authenticates and
    limits). Accepting goes through ``InviteeManager.accept_invitation``,
    as the per-id answer does: the same use counter and membership grant,
    and a row bound to the caller. Declining marks the caller's own pending
    row. Every state of a code that answers nothing is the same 404."""
    action = action.strip().lower()
    if action not in ("accept", "decline"):
        raise HTTPException(
            status_code=422, detail="action must be 'accept' or 'decline'"
        )
    if not code:
        raise _not_found()
    try:
        invitation = _invitation_by_code(code, model_registry)
        _assert_unexpired(invitation)
    except HTTPException as refused:
        if refused.status_code in (404, 410):
            raise _not_found()
        raise
    if not (invitation.team_id and invitation.role_id):
        raise _not_found()

    user_team_id = None
    if action == "decline":
        InviteeDB = InviteeModel.DB(model_registry.DB.manager.Base)
        own = InviteeDB.list(
            requester_id=env("ROOT_ID"),
            model_registry=model_registry,
            invitation_id=invitation.id,
            user_id=user_id,
            override_dto=InviteeModel,
            return_type="dto",
            filters=[
                InviteeDB.accepted_at.is_(None),
                InviteeDB.declined_at.is_(None),
            ],
        )
        if not own:
            raise _not_found()
        InviteeManager.as_root(model_registry).update(
            id=own[0].id, declined_at=datetime.now(timezone.utc)
        )
    else:
        if _is_live_member(user_id, invitation.team_id, model_registry):
            raise HTTPException(status_code=409, detail="Already a member of this team")
        invitees = InviteeManager(requester_id=user_id, model_registry=model_registry)
        try:
            result = invitees.accept_invitation(code, user_id)
        except HTTPException as refused:
            if refused.status_code in (404, 410):
                raise _not_found()
            raise
        user_team_id = result.get("user_team_id")

    base = model_registry.DB.manager.Base
    team = TeamModel.DB(base).get(
        requester_id=env("ROOT_ID"),
        model_registry=model_registry,
        id=invitation.team_id,
        return_type="dto",
        override_dto=TeamModel,
    )
    role = RoleModel.DB(base).get(
        requester_id=env("ROOT_ID"),
        model_registry=model_registry,
        id=invitation.role_id,
        return_type="dto",
        override_dto=RoleModel,
    )
    answer: Dict[str, Any] = {
        "action": "accepted" if action == "accept" else "declined",
        "invitation": {
            "id": str(invitation.id),
            "team_id": str(invitation.team_id),
            "role_id": str(invitation.role_id),
            "expires_at": invitation.expires_at,
        },
        "team": {"id": str(team.id), "name": team.name},
        "role": {"id": str(role.id), "name": role.name},
    }
    if user_team_id is not None:
        answer["user_team_id"] = str(user_team_id)
    return answer


APP_LEVEL_NEEDS_A_USER = (
    "an app-level invitation names a user; it cannot be sent to an address"
)


def _refuse_unanswerable() -> None:
    """422 for an invitation sent to an address with no code to answer it by
    (an app-level one). An app-level invitation is addressed to a user
    (``user_id``), who answers it; inviting an address to the app is not
    offered, an account's proved email included (Zephyrex Server,
    2026-12-09: a capability of its own, not part of vouching). Rows of
    that shape already stored are left: nobody can claim them."""
    raise HTTPException(status_code=422, detail=APP_LEVEL_NEEDS_A_USER)


def _invitation_code_for_reader(row: Dict[str, Any]) -> Dict[str, Any]:
    """``row`` (an ``invitations`` row being output) with ``code`` blank unless
    the reader may hand the invitation out. A team invitation's code admits
    whoever presents it at its role, so it goes to the team's admins
    (TeamAuthority), the invitation's creator and the user it is addressed to
    (its ``user_id``, or an invitee row with theirs; never by email, proved
    or not: an account that proved the address answers its row by the
    row's id, and the code would let it pass the invitation on); ROOT and
    SYSTEM see
    every code. A row converted with no reader known is blanked. Runs on every
    read path: a record, an include through an invitee, GraphQL."""
    if row.get("code") is None:
        return row
    reader = current_reader()
    if reader is None:
        return {**row, "code": None}
    me = reader.requester_id
    if server_side(me):
        return row
    if me in (str(row.get("created_by_user_id") or ""), str(row.get("user_id") or "")):
        return row
    invitation_id = str(row.get("id") or "")
    if invitation_id:
        key = ("invitee", invitation_id)
        if key not in reader.memo:
            InviteeDB = InviteeModel.DB(reader.model_registry.DB.manager.Base)
            reader.memo[key] = InviteeDB.exists(
                requester_id=env("ROOT_ID"),
                model_registry=reader.model_registry,
                filters=[
                    InviteeDB.invitation_id == invitation_id,
                    InviteeDB.user_id == me,
                ],
            )
        if reader.memo[key]:
            return row
    team_id = row.get("team_id")
    if team_id:
        key = ("administers", str(team_id))
        if key not in reader.memo:
            reader.memo[key] = TeamAuthority(
                me, str(team_id), reader.model_registry
            ).administers()
        if reader.memo[key]:
            return row
    return {**row, "code": None}


register_row_redactor("invitations", _invitation_code_for_reader)

InvitationModel.Manager = InvitationManager
InviteeModel.Manager = InviteeManager


# ---------------------------------------------------------------------------
# Hook registration (Scope #4). See metadata.BLL_Metadata for the rationale
# behind module-level registration.
# ---------------------------------------------------------------------------


def _hook_lookup(
    model_registry: Any, acceptance_type: str, **match: Any
) -> Optional[Dict[str, Any]]:
    """The one live, unexpired invitation ``match`` names, as the register
    and accept hooks read it, else None. Read through the entity's own
    list (live rows; its session is closed for it): the lookups used to
    open a raw session per call and never close it, so each sign-up with
    an invitation held a pooled connection. A code that names more than
    one invitation (from before codes were unique) names none."""
    InvitationDB = InvitationModel.DB(model_registry.DB.manager.Base)
    rows = InvitationDB.list(
        requester_id=env("ROOT_ID"),
        model_registry=model_registry,
        limit=2,
        return_type="dto",
        override_dto=InvitationModel,
        **match,
    )
    if len(rows) != 1 or _expired(rows[0].expires_at):
        return None
    inv = rows[0]
    return {
        "id": inv.id,
        "code": inv.code,
        "team_id": inv.team_id,
        "role_id": inv.role_id,
        "acceptance_type": acceptance_type,
    }


def _lookup_by_id(invitation_id: str, model_registry: Any) -> Optional[Dict[str, Any]]:
    return _hook_lookup(model_registry, "direct_email_invite", id=invitation_id)


def _lookup_by_code(
    invitation_code: str, model_registry: Any
) -> Optional[Dict[str, Any]]:
    if not invitation_code:
        return None
    return _hook_lookup(model_registry, "public_code", code=invitation_code)


def _apply_to_user(invitation, user_id, model_registry, vouched_email=None):
    """Apply ``invitation`` (a lookup's dict) to the user just registered or
    signed in: their invitee row accepted, their membership granted.

    An invitation is applied to the user it is addressed to, or, named by
    its code (``public_code``), to whoever holds the code, within its uses.
    Addressed means an invitee row naming the account, or a row for
    ``vouched_email`` when the account carries that address, or a row for
    the account's email once it is proved its owner's (#94,
    ``_proved_address``). ``vouched_email`` is for a sign-in whose identity
    provider vouched for the address (a verified assertion, an
    operator-trusted certificate or proxy); every other caller leaves it
    out. An unproved registering email addresses no one; and an id alone
    admits no one, since every member of the team reads it. Raises 410 for
    a code whose uses are spent."""
    user_manager = UserManager.as_root(model_registry)
    user = user_manager.get(id=user_id)
    user_email = (user.email or "").lower().strip() if hasattr(user, "email") else ""

    invitee_manager = InviteeManager.as_root(model_registry)
    InviteeDB = InviteeModel.DB(model_registry.DB.manager.Base)
    addressed = [InviteeDB.user_id == user_id]
    vouched = (vouched_email or "").lower().strip()
    if vouched and vouched == user_email:
        addressed.append(InviteeDB.email == vouched)
    elif _proved_address(user_id, user_email, model_registry):
        addressed.append(
            and_(InviteeDB.email == user_email, InviteeDB.user_id.is_(None))
        )
    existing_invitees = invitee_manager.list(
        invitation_id=invitation["id"], filters=[or_(*addressed)]
    )
    by_code = invitation.get("acceptance_type") == "public_code"
    if not existing_invitees and not by_code:
        logger.warning(
            "Invitation %s is not addressed to user %s; not applied",
            invitation["id"],
            user_id,
        )
        return
    _assert_unexpired(
        _live(
            InvitationModel, model_registry, "Invitation not found", id=invitation["id"]
        )
    )
    # The use, the acceptance and the membership are one unit of work: a
    # failure anywhere rolls all three back.
    with model_registry.database_manager.unit_of_work():
        _take_use(invitation["id"], model_registry, limited=not existing_invitees)
        if existing_invitees:
            invitee_manager.update(
                id=existing_invitees[0].id,
                accepted_at=datetime.now(timezone.utc),
                user_id=user_id,
            )
            _mark_use_taken(existing_invitees[0].id, model_registry)
        elif not user_email or not invitee_manager.list(
            invitation_id=invitation["id"], email=user_email
        ):
            # A row already for this address (unverified) is left as it is.
            accepted = invitee_manager.create(
                invitation_id=invitation["id"],
                email=user_email,
                accepted_at=datetime.now(timezone.utc),
                user_id=user_id,
            )
            _mark_use_taken(accepted.id, model_registry)
        if invitation.get("team_id") and invitation.get("role_id"):
            _grant_membership(
                user_id=user_id,
                team_id=invitation["team_id"],
                role_id=invitation["role_id"],
                model_registry=model_registry,
                direct=bool(existing_invitees),
            )


def _invitation_manager_factory(requester_id, target_team_id, model_registry, **kw):
    return InvitationManager(
        requester_id=requester_id,
        target_team_id=target_team_id,
        model_registry=model_registry,
        **kw,
    )


def _invitee_manager_factory(requester_id, target_id, model_registry, **kw):
    return InviteeManager(
        requester_id=requester_id,
        target_id=target_id,
        model_registry=model_registry,
        **kw,
    )


def _pending_invitations_for_user(
    user_id: str, email: Optional[str], model_registry: Any
) -> List[Dict[str, Any]]:
    """Invitations awaiting an answer: unrevoked, unexpired, with a pending
    invitee row addressed to the one asking (every addressed invitation has
    one, direct invitations included).

    Who is asking decides which rows count:
    - an account (``user_id``): rows naming that account, and the address
      rows for its ``email`` once the account has proved it its own (#94,
      ``_proved_address``). An unproved email is ignored: a match on it
      would show the team and the inviter to whoever registered the
      address;
    - no account yet (``user_id`` empty), from a sign-in that vouches for
      ``email`` (an identity provider asserted it, or a magic link proved
      the inbox): rows for that address.

    Each item carries its ``team``, ``role`` and the matching pending
    ``invitees`` rows. Reads run as root, which sees revoked rows, so they
    are excluded explicitly."""
    if not model_registry.is_model_bound(InvitationModel):
        return []
    Base = model_registry.DB.manager.Base
    InvitationDB = InvitationModel.DB(Base)
    InviteeDB = InviteeModel.DB(Base)
    root_id = env("ROOT_ID")

    def rows(db_cls: Any, *filters: Any, **kwargs: Any) -> List[Dict[str, Any]]:
        found: List[Dict[str, Any]] = db_cls.list(
            requester_id=root_id,
            model_registry=model_registry,
            filters=[db_cls.deleted_at.is_(None), *filters],
            **kwargs,
        )
        return found

    if user_id:
        addressed = InviteeDB.user_id == user_id
        proved = _proved_address(user_id, email, model_registry)
        if proved:
            addressed = or_(
                addressed,
                and_(InviteeDB.email == proved, InviteeDB.user_id.is_(None)),
            )
    elif email:
        addressed = InviteeDB.email == email.lower().strip()
    else:
        return []
    invitee_rows = rows(InviteeDB, addressed)
    answered = {
        row["invitation_id"]
        for row in invitee_rows
        if row["accepted_at"] or row["declined_at"]
    }
    pending_by_invitation: Dict[str, List[Dict[str, Any]]] = {}
    for row in invitee_rows:
        if not (row["accepted_at"] or row["declined_at"]):
            pending_by_invitation.setdefault(row["invitation_id"], []).append(
                {**row, "status": "pending"}
            )
    invitation_ids = set(pending_by_invitation) - answered
    if not invitation_ids:
        return []

    invitations = [
        invitation.model_dump(mode="json")
        for invitation in InvitationDB.list(
            requester_id=root_id,
            model_registry=model_registry,
            filters=[
                InvitationDB.deleted_at.is_(None),
                InvitationDB.id.in_(invitation_ids),
            ],
            return_type="dto",
            override_dto=InvitationModel,
        )
        if not _expired(invitation.expires_at)
    ]
    if user_id:
        # Read as root, so the reader's redaction has not run: the code goes
        # only to those the invitation or a row of theirs names
        # (``_invitation_code_for_reader``). An account that reached the
        # invitation by an address it has proved answers that row by its
        # id; the code would let it pass the invitation on.
        named = {
            row["invitation_id"]
            for row in invitee_rows
            if str(row["user_id"] or "") == str(user_id)
        }
        for invitation in invitations:
            if invitation["id"] not in named and str(user_id) not in (
                str(invitation.get("user_id") or ""),
                str(invitation.get("created_by_user_id") or ""),
            ):
                invitation["code"] = None
    team_ids = {i["team_id"] for i in invitations if i["team_id"]}
    role_ids = {i["role_id"] for i in invitations if i["role_id"]}
    TeamDB = TeamModel.DB(Base)
    RoleDB = RoleModel.DB(Base)
    teams = (
        {t["id"]: t for t in rows(TeamDB, TeamDB.id.in_(team_ids))} if team_ids else {}
    )
    roles = (
        {r["id"]: r for r in rows(RoleDB, RoleDB.id.in_(role_ids))} if role_ids else {}
    )

    pending = []
    for invitation in invitations:
        item = {
            **invitation,
            "team": teams.get(invitation["team_id"]),
            "role": roles.get(invitation["role_id"]),
        }
        if invitation["id"] in pending_by_invitation:
            item["invitees"] = pending_by_invitation[invitation["id"]]
        pending.append(item)
    return pending


def _bound_on(model: Any, declarative_base: Any) -> bool:
    """Whether the app on ``declarative_base`` bound ``model``: its registry
    builds every bound model's class on its base at startup, so an app that
    did not load this extension has neither class there (nor the tables)."""
    built = getattr(declarative_base, "_pydantic_models", None)
    return isinstance(built, dict) and f"{model.__module__}.{model.__name__}" in built


def _invitation_db_class(declarative_base):
    """Return the SA model bound to ``declarative_base`` for the
    ``invitations`` table, or None when that app did not load this extension.
    Consumed by ``StaticPermissions`` so the core permission filter can
    include invitation-driven team access without importing the extension
    directly. Importing this module registers the hook in every app in the
    process, so the hook itself has to ask whether this one has the table;
    building the class regardless made every sign-in in an app without the
    extension query a missing ``invitations`` table."""
    if not _bound_on(InvitationModel, declarative_base):
        return None
    return InvitationModel.DB(declarative_base)


def _invitee_db_class(declarative_base):
    """As ``_invitation_db_class``, for the ``invitees`` table."""
    if not _bound_on(InviteeModel, declarative_base):
        return None
    return InviteeModel.DB(declarative_base)


try:
    from zephyrex.logic.BLL_Auth import register_invitation_hooks

    register_invitation_hooks(
        lookup_by_id=_lookup_by_id,
        lookup_by_code=_lookup_by_code,
        apply_to_user=_apply_to_user,
        invitation_manager_factory=_invitation_manager_factory,
        invitee_manager_factory=_invitee_manager_factory,
        pending_invitations_for_user=_pending_invitations_for_user,
        answer_by_code=_answer_by_code,
        invitation_db_class=_invitation_db_class,
        invitee_db_class=_invitee_db_class,
    )
except ImportError:
    pass


__all__ = [
    "InvitationModel",
    "InvitationManager",
    "InvitationAcceptanceResponse",
    "InviteeModel",
    "InviteeManager",
]
