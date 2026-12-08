# SPDX-License-Identifier: AGPL-3.0-or-later
"""Data residency BLL for auth_privacy.

Two responsibilities:

* ``DataRegionModel`` — catalog of regions a tenant may pin data to.
* ``DataResidencyPreferenceModel`` — per-user OR per-team binding from a
  data type ("user_data", "files", "analytics") to a region.

The original "auth_privacy" extension also drafted GDPR consent /
data-deletion / anonymization workflows in EXT_Auth_Privacy.py; those
overlap with the ``privacy`` extension's PII handling and the
``audit_retention`` extension's purge pipeline. This BLL keeps only the
non-overlapping residency state. The consent and deletion request work
is tracked in the audit follow-up.

Pattern reference: ``auth_invitations/BLL_Invitations.py``,
``zephyrex.extensions.Residency`` (jurisdiction registry).
"""

from typing import Any, ClassVar, List, Optional, Type

from fastapi import HTTPException
from pydantic import BaseModel, Field, model_validator

from zephyrex.pydantic2.fastapi import AuthType, RouteType, RouterMixin
from zephyrex.logic.AbstractLogicManager import (
    AbstractBLLManager,
    ApplicationModel,
    ModelMeta,
    StringSearchModel,
    UpdateMixinModel,
)


class DataRegionModel(
    ApplicationModel,
    UpdateMixinModel,
    metaclass=ModelMeta,
):
    """A data region a tenant may pin residency to."""

    Manager: ClassVar[Type["DataRegionManager"]] = None  # type: ignore[assignment]
    name: str = Field(..., description="Region identifier, e.g. 'eu-west-1'")
    description: Optional[str] = Field(None, description="Human-readable description")
    is_available: bool = Field(True, description="Whether new data may be placed here")
    compliance_level: Optional[str] = Field(
        None, description="One of 'gdpr', 'hipaa', etc."
    )

    table_comment: ClassVar[str] = (
        "Catalog of data regions tenants may pin residency to"
    )
    # A catalog every user reads to choose a region: the regions SYSTEM
    # writes (DataRegionManager writes every region as SYSTEM) are every
    # user's to view. No row of it belongs to a user or team.
    shared_when_system: ClassVar[bool] = True

    class Create(BaseModel):
        name: str
        description: Optional[str] = None
        is_available: bool = True
        compliance_level: Optional[str] = None

    class Update(BaseModel):
        description: Optional[str] = None
        is_available: Optional[bool] = None
        compliance_level: Optional[str] = None

    class Search(ApplicationModel.Search, UpdateMixinModel.Search):
        name: Optional[StringSearchModel] = None
        compliance_level: Optional[StringSearchModel] = None
        is_available: Optional[bool] = None


class DataResidencyPreferenceModel(
    ApplicationModel,
    UpdateMixinModel,
    metaclass=ModelMeta,
):
    """Per-user OR per-team mapping of a data-type to a region."""

    Manager: ClassVar[Type["DataResidencyPreferenceManager"]] = None  # type: ignore[assignment]
    user_id: Optional[str] = Field(
        None, description="User this preference belongs to (xor team_id)"
    )
    team_id: Optional[str] = Field(
        None, description="Team this preference belongs to (xor user_id)"
    )
    data_type: str = Field(
        ..., description="Data category: 'user_data' | 'files' | 'analytics' | ..."
    )
    region_id: str = Field(..., description="Reference to ``DataRegionModel.id``")

    table_comment: ClassVar[str] = "Per-tenant data-residency pinning"

    class Create(BaseModel):
        data_type: str
        region_id: str
        user_id: Optional[str] = None
        team_id: Optional[str] = None

        @model_validator(mode="after")
        def _user_xor_team(self):
            if (self.user_id is None) == (self.team_id is None):
                raise HTTPException(
                    status_code=422,
                    detail="exactly one of user_id or team_id must be set",
                )
            return self

    class Update(BaseModel):
        region_id: Optional[str] = None

    class Search(ApplicationModel.Search, UpdateMixinModel.Search):
        user_id: Optional[StringSearchModel] = None
        team_id: Optional[StringSearchModel] = None
        data_type: Optional[StringSearchModel] = None
        region_id: Optional[StringSearchModel] = None


class DataRegionManager(AbstractBLLManager, RouterMixin):
    _model = DataRegionModel
    prefix: ClassVar[Optional[str]] = "/v1/privacy/data-regions"
    tags: ClassVar[Optional[List[str]]] = ["Data Residency"]
    auth_type: ClassVar[AuthType] = AuthType.JWT
    # Region catalog is read-only for normal users; ROOT_ID admin
    # endpoints (e.g. an internal control-plane CLI) seed and maintain
    # the catalog. Non-root callers get GET/LIST/SEARCH only.
    routes_to_register: ClassVar[Optional[List[RouteType]]] = [
        RouteType.GET,
        RouteType.LIST,
        RouteType.SEARCH,
    ]

    def create_validation(self, entity) -> None:
        from zephyrex.database.StaticPermissions import is_root_id, is_system_id

        if not (is_root_id(self.requester.id) or is_system_id(self.requester.id)):
            raise HTTPException(
                status_code=403,
                detail="Region catalog is administered by ROOT and SYSTEM only",
            )

    def create(self, **kwargs: Any) -> Any:
        """A region is written as SYSTEM, so every user can read it
        (``shared_when_system``): a row ROOT writes is ROOT's alone. Only
        ROOT and SYSTEM may add one (``create_validation``)."""
        from zephyrex.database.StaticPermissions import is_root_id
        from zephyrex.lib.Environment import env

        if is_root_id(self.requester.id):
            with DataRegionManager(
                requester_id=env("SYSTEM_ID"), model_registry=self.model_registry
            ) as catalog:
                return catalog.create(**kwargs)
        return super().create(**kwargs)


class DataResidencyPreferenceManager(AbstractBLLManager, RouterMixin):
    _model = DataResidencyPreferenceModel
    prefix: ClassVar[Optional[str]] = "/v1/privacy/data-residency"
    tags: ClassVar[Optional[List[str]]] = ["Data Residency"]
    auth_type: ClassVar[AuthType] = AuthType.JWT
    # A user may only set their own residency preference. Where a team's
    # data lives is the team's decision: a live admin of the team sets,
    # changes and removes it (TeamAuthority, as for team API keys);
    # members read it (Finding 15).
    _CALLER_OWNED_FIELDS: ClassVar[tuple] = ("user_id",)

    def _assert_administers(self, team_id: Optional[str]) -> None:
        """403 unless ``team_id`` is None or the requester is a live admin
        of that team (root and system always are)."""
        if team_id is None:
            return
        from zephyrex.logic.BLL_Auth.team_authority import TeamAuthority

        if not TeamAuthority(
            self.requester.id, str(team_id), self.model_registry
        ).administers():
            raise HTTPException(
                status_code=403,
                detail="Only a team admin can manage the team's data residency",
            )

    def create_validation(self, entity) -> None:
        self._assert_administers(entity.team_id)

    def update(self, id: str, **kwargs: Any) -> Any:
        self._assert_administers(self.get(id=id).team_id)
        return super().update(id, **kwargs)

    def delete(self, id: str) -> None:
        self._assert_administers(self.get(id=id).team_id)
        super().delete(id)


DataRegionModel.Manager = DataRegionManager
DataResidencyPreferenceModel.Manager = DataResidencyPreferenceManager
