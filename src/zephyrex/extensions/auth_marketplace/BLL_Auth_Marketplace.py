# SPDX-License-Identifier: AGPL-3.0-or-later
"""Marketplace BLL: links users and teams to payment providers.

Owns ``UserPaymentPortalModel`` and ``TeamPaymentPortalModel``, the
side-tables that record which payment provider holds each tenant's
payment portal (Stripe customer ID, etc.). The actual payment processing
lives in the ``payment`` extension; this extension only owns the linkage
state.

Pattern reference: ``auth_invitations/BLL_Invitations.py``.
"""

from datetime import datetime, timezone
from typing import Any, ClassVar, Dict, List, Optional, Type

from fastapi import HTTPException
from pydantic import BaseModel, Field

from zephyrex.lib.DateTimeUtils import ensure_utc
from zephyrex.logic.AbstractLogicManager.ownership import each_created, server_side
from zephyrex.logic.BLL_Auth.team_authority import TeamAuthority, live_membership_role
from zephyrex.logic.RootAccess import live_rows
from zephyrex.pydantic2.fastapi import AuthType, RouterMixin
from zephyrex.logic.AbstractLogicManager import (
    AbstractBLLManager,
    ApplicationModel,
    ModelMeta,
    StringSearchModel,
    UpdateMixinModel,
)
from zephyrex.logic.BLL_Auth import (
    TeamModel,
    UserModel,
)


class UserPaymentPortalModel(
    ApplicationModel,
    UpdateMixinModel,
    UserModel.Reference,
    metaclass=ModelMeta,
):
    """Per-user link to a payment provider (e.g. Stripe customer)."""

    Manager: ClassVar[Type["UserPaymentPortalManager"]] = None  # type: ignore[assignment]
    payment_portal_id: str = Field(
        ..., description="Reference to a registered payment provider"
    )
    customer_id: Optional[str] = Field(
        None, description="Customer ID at the payment provider, if assigned"
    )

    table_comment: ClassVar[str] = (
        "Per-user link to a payment provider; one row per (user, provider) pair"
    )

    class Create(BaseModel, UserModel.Reference.ID):
        payment_portal_id: str
        customer_id: Optional[str] = None

    class Update(BaseModel):
        customer_id: Optional[str] = None

    class Search(
        ApplicationModel.Search,
        UpdateMixinModel.Search,
        UserModel.Reference.ID.Search,
    ):
        payment_portal_id: Optional[StringSearchModel] = None
        customer_id: Optional[StringSearchModel] = None


class TeamPaymentPortalModel(
    ApplicationModel,
    UpdateMixinModel,
    TeamModel.Reference,
    UserModel.Reference.Optional,
    metaclass=ModelMeta,
):
    """Per-team link to a payment provider (creator user_id is optional)."""

    Manager: ClassVar[Type["TeamPaymentPortalManager"]] = None  # type: ignore[assignment]
    payment_portal_id: str = Field(...)
    customer_id: Optional[str] = Field(None)

    table_comment: ClassVar[str] = (
        "Per-team link to a payment provider; one row per (team, provider) pair"
    )

    class Create(
        BaseModel,
        TeamModel.Reference.ID,
        UserModel.Reference.ID.Optional,
    ):
        payment_portal_id: str
        customer_id: Optional[str] = None

    class Update(BaseModel):
        customer_id: Optional[str] = None

    class Search(
        ApplicationModel.Search,
        UpdateMixinModel.Search,
        TeamModel.Reference.ID.Search,
        UserModel.Reference.ID.Search,
    ):
        payment_portal_id: Optional[StringSearchModel] = None
        customer_id: Optional[StringSearchModel] = None


class UserPaymentPortalManager(AbstractBLLManager, RouterMixin):
    _model = UserPaymentPortalModel
    prefix: ClassVar[Optional[str]] = "/v1/marketplace/user-portals"
    tags: ClassVar[Optional[List[str]]] = ["Marketplace"]
    auth_type: ClassVar[AuthType] = AuthType.JWT
    # Refuse cross-user payment-portal claims at the BLL layer; a user
    # can only attach a payment portal to their own account.
    _CALLER_OWNED_FIELDS: ClassVar[tuple] = ("user_id",)


def _live_team_ids(user_id: str, model_registry: Any) -> List[str]:
    """The live teams ``user_id`` belongs to now: an enabled, unexpired
    membership of a team that is not deleted (as ``live_membership_role``)."""
    from zephyrex.logic.BLL_Auth.user_team import UserTeamModel

    now = datetime.now(timezone.utc)
    held = {
        str(membership.team_id)
        for membership in live_rows(
            UserTeamModel,
            model_registry,
            where=lambda db: [db.user_id == user_id, db.enabled == True],
        )
        if membership.expires_at is None or ensure_utc(membership.expires_at) > now
    }
    if not held:
        return []
    return [
        str(team.id)
        for team in live_rows(
            TeamModel, model_registry, where=lambda db: [db.id.in_(sorted(held))]
        )
    ]


class TeamPaymentPortalManager(AbstractBLLManager, RouterMixin):
    """A team's payment-portal links: the team's, not their creator's.

    Only an admin of the team (through a live membership; no billing role
    exists) creates, changes or removes one; its live members read them.
    Anyone else is answered 404, as for a team they cannot see, even on a
    row that names them as its user (the generic filter would let a row's
    user or creator read it); a plain member changing one is 403, as for
    any other team-admin action. A link's team_id never changes. Held here,
    in the manager, so every caller (REST, GraphQL, the SDK, BLL) is."""

    _model = TeamPaymentPortalModel
    prefix: ClassVar[Optional[str]] = "/v1/marketplace/team-portals"
    tags: ClassVar[Optional[List[str]]] = ["Marketplace"]
    auth_type: ClassVar[AuthType] = AuthType.JWT
    # ``user_id`` is the creating user; ``team_id`` (the owner) is checked
    # against a live admin membership below.
    _CALLER_OWNED_FIELDS: ClassVar[tuple] = ("user_id",)

    @property
    def _me(self) -> str:
        return str(self.requester.id)

    def _require_admin(self, team_id: Any) -> None:
        """404 unless the requester is a live member of ``team_id``; 403
        unless that membership administers it. ROOT and SYSTEM pass."""
        if server_side(self._me):
            return
        if (
            team_id is None
            or live_membership_role(self._me, str(team_id), self.model_registry) is None
        ):
            raise HTTPException(status_code=404, detail="Team not found")
        if not TeamAuthority(self._me, str(team_id), self.model_registry).administers():
            raise HTTPException(
                status_code=403, detail="Only a team admin can manage this team"
            )

    def create(self, **kwargs: Any) -> Any:
        def admin_of_its_team(fields: Dict[str, Any]) -> Dict[str, Any]:
            self._require_admin(fields.get("team_id", kwargs.get("team_id")))
            return fields

        return super().create(**each_created(kwargs, admin_of_its_team))

    def get(self, include: Any = None, fields: Any = None, **kwargs: Any) -> Any:
        found = super().get(include=include, fields=fields, **kwargs)
        if not server_side(self._me) and str(found.team_id) not in _live_team_ids(
            self._me, self.model_registry
        ):
            raise HTTPException(status_code=404, detail="TeamPaymentPortal not found")
        return found

    def _query(self, *, filters: Optional[List[Any]], **kwargs: Any) -> Any:
        if not server_side(self._me):
            teams = _live_team_ids(self._me, self.model_registry)
            filters = [*(filters or []), self.DB.team_id.in_(teams)]
        return super()._query(filters=filters, **kwargs)

    def update(self, id: str, **kwargs: Any) -> Any:
        if "team_id" in kwargs:
            raise HTTPException(
                status_code=422, detail="A payment portal stays with its team"
            )
        self._require_admin(self.get(id=id).team_id)
        return super().update(id, **kwargs)

    def delete(self, id: str) -> None:
        self._require_admin(self.get(id=id).team_id)
        super().delete(id)


UserPaymentPortalModel.Manager = UserPaymentPortalManager
TeamPaymentPortalModel.Manager = TeamPaymentPortalManager
