# SPDX-License-Identifier: AGPL-3.0-or-later
"""Which extensions a team's agents and chains may use.

A team rules each extension ``off``, ``on`` or up to each ``user``; without a
rule it is up to each user, and a user who has chosen nothing has it on. The
rule is the agent's or chain's own team's, whoever's turn it is; one without a
team follows its user's choice alone. The choice asked is the user's it acts
as.

A rule takes tools away and grants none: an agent still needs its grants, and
what a user may do with an extension's own routes is the permission system's.
"""

from typing import Any, ClassVar, List, Literal, Optional, Set

from fastapi import HTTPException
from pydantic import BaseModel, Field

from zephyrex.logic.AbstractLogicManager import (
    AbstractBLLManager,
    ApplicationModel,
    ModelMeta,
    StringSearchModel,
    UpdateMixinModel,
)
from zephyrex.logic.BLL_Auth import TeamModel, UserModel
from zephyrex.logic.BLL_Auth.team_authority import TeamAuthority
from zephyrex.logic.BLL_Extensions import ExtensionModel
from zephyrex.logic.RootAccess import live_row, live_rows
from zephyrex.pydantic2.fastapi import AuthType, RouterMixin

OFF, ON, UP_TO_USER = "off", "on", "user"
ExtensionRule = Literal["off", "on", "user"]


class TeamExtensionModel(
    ApplicationModel.Optional,
    UpdateMixinModel,
    TeamModel.Reference,
    ExtensionModel.Reference,
    metaclass=ModelMeta,
):
    rule: ExtensionRule = Field(
        "user",
        description="off or on for the whole team, or up to each user",
    )

    table_comment: ClassVar[str] = (
        "A TeamExtension says whether a Team's agents and chains may use an "
        "Extension: never, always, or as each user chooses."
    )

    class Create(BaseModel, TeamModel.Reference.ID, ExtensionModel.Reference.ID):
        rule: ExtensionRule = Field(
            "user", description="off or on for the whole team, or up to each user"
        )

    class Update(BaseModel):
        rule: Optional[ExtensionRule] = Field(
            None, description="off or on for the whole team, or up to each user"
        )

    class Search(
        ApplicationModel.Search,
        UpdateMixinModel.Search,
        TeamModel.Reference.ID.Search,
        ExtensionModel.Reference.ID.Search,
    ):
        rule: Optional[StringSearchModel] = None


class UserExtensionModel(
    ApplicationModel.Optional,
    UpdateMixinModel,
    UserModel.Reference,
    ExtensionModel.Reference,
    metaclass=ModelMeta,
):
    enabled: bool = Field(
        True, description="Whether the user's agents and chains may use it"
    )

    table_comment: ClassVar[str] = (
        "A UserExtension is a User's own choice whether their agents and "
        "chains may use an Extension, where their Team leaves it to them."
    )

    class Create(BaseModel, UserModel.Reference.ID, ExtensionModel.Reference.ID):
        enabled: bool = Field(
            True, description="Whether the user's agents and chains may use it"
        )

    class Update(BaseModel):
        enabled: Optional[bool] = Field(
            None, description="Whether the user's agents and chains may use it"
        )

    class Search(
        ApplicationModel.Search,
        UpdateMixinModel.Search,
        UserModel.Reference.ID.Search,
        ExtensionModel.Reference.ID.Search,
    ):
        enabled: Optional[bool] = None


def _one_per_extension(manager: Any, extension_id: str, **owner: str) -> None:
    """404 for an extension that isn't there, 409 for a second row about it."""
    registry = manager.model_registry
    if live_row(ExtensionModel, registry, where=lambda db: [db.id == extension_id]):
        if not manager.list(extension_id=extension_id, **owner):
            return
        raise HTTPException(
            status_code=409, detail="There is one for that extension: change it"
        )
    raise HTTPException(status_code=404, detail="Extension not found")


class TeamExtensionManager(AbstractBLLManager, RouterMixin):
    """A team's rules: its admins set them, its members read them."""

    _model = TeamExtensionModel

    prefix: ClassVar[Optional[str]] = "/v1/team-extension"
    tags: ClassVar[Optional[List[str]]] = ["Extension Rules"]
    auth_type: ClassVar[AuthType] = AuthType.JWT

    def _assert_administers(self, team_id: Any) -> None:
        if not TeamAuthority(
            self.requester.id, str(team_id), self.model_registry
        ).administers():
            raise HTTPException(
                status_code=403,
                detail="Only a team admin can say which extensions the team uses",
            )

    def create_validation(self, entity: Any) -> None:
        self._assert_administers(entity.team_id)
        _one_per_extension(self, entity.extension_id, team_id=entity.team_id)

    def update(self, id: str, **kwargs: Any) -> Any:
        self._assert_administers(self.get(id=id).team_id)
        return super().update(id, **kwargs)

    def delete(self, id: str) -> None:
        self._assert_administers(self.get(id=id).team_id)
        super().delete(id)


class UserExtensionManager(AbstractBLLManager, RouterMixin):
    """A user's own choices. One the team has ruled on is kept, unused."""

    _model = UserExtensionModel

    prefix: ClassVar[Optional[str]] = "/v1/user-extension"
    tags: ClassVar[Optional[List[str]]] = ["Extension Rules"]
    auth_type: ClassVar[AuthType] = AuthType.JWT
    _CALLER_OWNED_FIELDS: ClassVar[tuple] = ("user_id",)

    def create_validation(self, entity: Any) -> None:
        _one_per_extension(self, entity.extension_id, user_id=entity.user_id)


def switched_off(model_registry: Any, team_id: Optional[str], user_id: str) -> Set[str]:
    """The names of the extensions an agent or chain of ``team_id``, acting
    as ``user_id``, may not use. Of two rows about one extension (made at the
    same moment) the stricter counts."""
    rules = (
        live_rows(
            TeamExtensionModel,
            model_registry,
            where=lambda db: [db.team_id == team_id],
        )
        if team_id
        else []
    )
    off = {str(row.extension_id) for row in rules if row.rule == OFF}
    ruled_on = {str(row.extension_id) for row in rules if row.rule == ON}
    refused = {
        str(row.extension_id)
        for row in live_rows(
            UserExtensionModel,
            model_registry,
            where=lambda db: [db.user_id == user_id, db.enabled.is_(False)],
        )
    }
    off |= refused - ruled_on
    if not off:
        return set()
    return {
        str(row.name)
        for row in live_rows(
            ExtensionModel, model_registry, where=lambda db: [db.id.in_(sorted(off))]
        )
    }


TeamExtensionModel.Manager = TeamExtensionManager
UserExtensionModel.Manager = UserExtensionManager
