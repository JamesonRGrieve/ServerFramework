# SPDX-License-Identifier: AGPL-3.0-or-later
from typing import TYPE_CHECKING, Any, ClassVar, Dict, List, Optional, Type

from fastapi import HTTPException

from pydantic import Field, field_validator

from zephyrex.logic.AbstractLogicManager import child_manager
from zephyrex.lib.Environment import env
from zephyrex.pydantic2.fastapi import AuthType, RouterMixin
from zephyrex.logic.AbstractLogicManager import (
    AbstractBLLManager,
    ApplicationModel,
    ImageMixinModel,
    ModelMeta,
    NameMixinModel,
    ParentMixinModel,
    StringSearchModel,
    UpdateMixinModel,
)
from zephyrex.logic.BLL_Auth._shared import (
    BaseModel,
    _invitation_hooks,
    _metadata_hooks,
    _validate_team_name,
)


class TeamModel(
    ApplicationModel.Optional,
    UpdateMixinModel.Optional,
    ParentMixinModel.Optional,
    NameMixinModel.Optional,
    ImageMixinModel.Optional,
    metaclass=ModelMeta,
):
    Manager: ClassVar[Type["TeamManager"]] = None  # type: ignore[assignment]
    description: Optional[str] = Field(None, description="Team description")

    # Database metadata for SQLAlchemy generation
    table_comment: ClassVar[str] = "Teams to which users can belong"
    seed_data: ClassVar[List[Dict[str, Any]]] = [
        {
            "id": "FFFFFFFF-FFFF-FFFF-0000-FFFFFFFFFFFF",
            "name": "System",
            "parent_id": None,
        }
    ]

    @classmethod
    def user_has_read_access(
        cls, user_id, id, db, referred=False, db_manager=None, model_registry=None
    ):
        """Whether ``user_id`` may read team ``id``: VIEW permission."""
        from zephyrex.database.StaticPermissions import (
            PermissionResult,
            PermissionType,
            check_permission,
            is_root_id,
            is_system_user_id,
        )

        # ROOT_ID has read access to everything
        if is_root_id(user_id):
            return True

        # SYSTEM_ID has read access to all teams
        if is_system_user_id(user_id):
            return True

        # Get the team to check creator and deletion rules
        team = None
        if isinstance(id, str):
            team = (
                db.query(cls.DB(db_manager.Base))
                .filter(cls.DB(db_manager.Base).id == id)
                .first()
            )
            if not team:
                return False

            # Check if record is deleted - only ROOT_ID can see
            if hasattr(team, "deleted_at") and team.deleted_at is not None:
                return False

            # Teams created by ROOT_ID can only be viewed by ROOT_ID
            if team.created_by_user_id == env("ROOT_ID"):
                return False

            # Teams created by TEMPLATE_ID can be viewed by everyone
            if team.created_by_user_id == env("TEMPLATE_ID"):
                return True

        # For non-referred checks, check read permissions
        if not referred:
            result, _ = check_permission(user_id, cls.DB, id, db, PermissionType.VIEW)
            return result == PermissionResult.GRANTED

        return False

    class Create(
        BaseModel, NameMixinModel, ParentMixinModel.Optional, ImageMixinModel.Optional
    ):
        description: Optional[str] = Field(None, description="Team description")

        @field_validator("name")
        @classmethod
        def validate_name(cls, v):
            return _validate_team_name(v)

    class Update(
        BaseModel,
        NameMixinModel.Optional,
        ParentMixinModel.Optional,
        ImageMixinModel.Optional,
    ):
        description: Optional[str] = Field(None, description="Team description")

        @field_validator("name")
        @classmethod
        def validate_name(cls, v):
            return _validate_team_name(v)

    class Search(
        ApplicationModel.Search,
        NameMixinModel.Search,
        ParentMixinModel.Search,
        ImageMixinModel.Search,
    ):
        description: Optional[StringSearchModel] | None = None


if TYPE_CHECKING:
    from zephyrex.logic.BLL_Auth.role import RoleManager
    from zephyrex.logic.BLL_Auth.user_team import UserTeamManager


def _user_team_manager() -> Type["UserTeamManager"]:
    # Imported when first used: user_team imports this module.
    from zephyrex.logic.BLL_Auth.user_team import UserTeamManager

    return UserTeamManager


def _role_manager() -> Type["RoleManager"]:
    # Imported when first used: role imports this module.
    from zephyrex.logic.BLL_Auth.role import RoleManager

    return RoleManager


class TeamManager(AbstractBLLManager, RouterMixin):
    _model = TeamModel
    _entity_label: ClassVar[Optional[str]] = "Team"

    # RouterMixin configuration
    prefix: ClassVar[Optional[str]] = "/v1/team"
    tags: ClassVar[Optional[List[str]]] = ["Team Management"]
    auth_type: ClassVar[AuthType] = AuthType.JWT
    factory_params: ClassVar[List[str]] = ["target_team_id"]
    auth_dependency: ClassVar[Optional[str]] = "get_auth_user"
    custom_routes: ClassVar[List[Dict[str, Any]]] = [
        {
            "path": "/{id}/user",
            "method": "get",
            "function": "get_team_users",
            "summary": "Get team users",
            "description": "Gets users belonging to a team.",
            "response_model": "UserTeamModel.Network.ResponsePlural",
            "status_code": 200,
        },
        {
            "path": "/{team_id}/user/{user_id}",
            "method": "patch",
            "function": "patch_role",
            "summary": "Update user role",
            "description": "Updates a user's role within a team.",
            "response_model": "Dict[str, str]",
            "status_code": 200,
        },
        {
            "path": "/{team_id}/user/{user_id}",
            "method": "delete",
            "function": "remove_member",
            "summary": "Remove a member (or leave the team)",
            "description": "A team admin removes a member at or below their own "
            "role; any member may remove themselves. The last admin cannot "
            "be removed (409).",
            "status_code": 204,
        },
    ]
    nested_resources: ClassVar[Dict[str, Any]] = {
        "invitation": {
            "child_resource_name": "invitation",
            "manager_property": "invitations",
            "child_manager_class": lambda: getattr(
                __import__(
                    "zephyrex.extensions.auth_invitations.BLL_Invitations",
                    fromlist=["InvitationManager"],
                ),
                "InvitationManager",
            ),
            # child_network_model_cls will be inferred from the manager
            "routes_to_register": [
                "get",
                "list",
                "create",
                "search",
                "update",
                "batch_update",
            ],
            "custom_routes": [
                {
                    "path": "",
                    "method": "delete",
                    "function": "revoke_all_invitations",
                    "summary": "Revoke all invitations",
                    "description": "Revokes ALL open invitations for a team.",
                    "status_code": 204,
                },
            ],
        },
        "metadata": {
            "child_resource_name": "metadata",
            "manager_property": "team_metadata",
            "child_manager_class": lambda: getattr(
                __import__(
                    "zephyrex.extensions.metadata.BLL_Metadata",
                    fromlist=["TeamMetadataManager"],
                ),
                "TeamMetadataManager",
            ),
            # child_network_model_cls will be inferred from the manager
        },
        "role": {
            "child_resource_name": "role",
            "manager_property": "roles",
            "child_manager_class": lambda: getattr(
                __import__("zephyrex.logic.BLL_Auth", fromlist=["RoleManager"]),
                "RoleManager",
            ),
            # child_network_model_cls will be inferred from the manager
            "routes_to_register": [
                "create",
                "list",
                "search",
                "get",
                "update",
                "delete",
                "batch_update",
                "batch_delete",
            ],
        },
    }

    def __init__(
        self,
        requester_id: str,
        target_id: Optional[str] | None = None,
        target_team_id: Optional[str] | None = None,
        model_registry: Optional[Any] | None = None,
    ):
        super().__init__(
            requester_id=requester_id,
            target_id=target_id,
            target_team_id=target_team_id,
            model_registry=model_registry,
        )
        self._team_metadata = None
        self._invitations = None

    @property
    def team_metadata(self):
        if self._team_metadata is None:
            factory = _metadata_hooks["team_manager_factory"]
            if factory is None:
                raise HTTPException(
                    status_code=503,
                    detail="metadata extension not loaded; team metadata unavailable",
                )
            self._team_metadata = factory(
                requester_id=self.requester.id,
                target_team_id=self.target_team_id,
                model_registry=self.model_registry,
                parent=self,
            )
            if self._team_metadata is None:
                raise HTTPException(
                    status_code=503,
                    detail="metadata extension not bound to this registry",
                )
        return self._team_metadata

    user_teams = child_manager(
        _user_team_manager, target_id="target_user_id", parent=True
    )

    roles = child_manager(_role_manager, target_id=None, parent=True)

    @property
    def invitations(self):
        if self._invitations is None:
            factory = _invitation_hooks["invitation_manager_factory"]
            if factory is None:
                raise HTTPException(
                    status_code=503,
                    detail="auth_invitations extension not loaded; "
                    "team invitations unavailable",
                )
            self._invitations = factory(
                requester_id=self.requester.id,
                target_team_id=self.target_team_id,
                model_registry=self.model_registry,
                parent=self,
            )
        return self._invitations

    def create(self, **kwargs):
        """Create a team with metadata"""
        # Extract metadata fields (non-model fields)
        metadata_fields = {}
        model_fields = {}

        # Get the model fields for comparison
        model_fields_set = set(self.Model.Create.__annotations__.keys())
        # TODO #51 Add fields from mixins dynamically that might not be in annotations
        model_fields_set.add("name")
        model_fields_set.add("parent_id")
        model_fields_set.add("description")
        model_fields_set.add("image_url")

        for key, value in kwargs.items():
            if key in model_fields_set:
                model_fields[key] = value
            else:
                metadata_fields[key] = value

        # Create the team first
        team = super().create(**model_fields)

        if not team:
            return team

        from zephyrex.logic.BLL_Auth.user_team import UserTeamManager, UserTeamModel

        # Team, its creator's membership and its metadata are one unit: if a
        # later write fails, the earlier ones are taken back (as root, which
        # wrote or may remove them), so no team is left without its metadata
        # and no membership names a team that failed.
        # TODO(SF Data unit of work): once the manager unit of work is on
        # main, make these writes one unit of work instead of compensating
        # by soft-delete.
        membership = None
        try:
            # A team's creator is its first admin: the server grants that,
            # as root, since no one administers the team yet. It comes
            # first: the metadata names the team, and a record naming a team
            # is made by a live member of it.
            membership = UserTeamManager.as_root(self.model_registry).create(
                team_id=team.id, user_id=self.requester.id, role_id=env("ADMIN_ROLE_ID")
            )
            # The metadata is the creator's own, so they may change it.
            for key, value in metadata_fields.items():
                self.team_metadata.create(
                    team_id=team.id,
                    key=key,
                    value=str(value),
                )
        except BaseException:
            base = self.model_registry.DB.manager.Base
            if membership is not None:
                UserTeamModel.DB(base).delete(
                    requester_id=env("ROOT_ID"),
                    model_registry=self.model_registry,
                    id=membership.id,
                )
            self.DB.delete(
                requester_id=env("ROOT_ID"),
                model_registry=self.model_registry,
                id=team.id,
            )
            raise

        return team

    def update(self, id: str, **kwargs):
        """Update a team with metadata. Who may is the core EDIT rule alone,
        applied by the base update: a team the requester can't change answers
        404 whether or not it exists, as a read does."""
        # Extract metadata fields (non-model fields)
        metadata_fields = {}
        model_fields = {}

        # Get the model fields for comparison
        model_fields_set = set(self.Model.Update.__annotations__.keys())
        # TODO #51 Add fields from mixins dynamically that might not be in annotations
        model_fields_set.add("name")
        model_fields_set.add("parent_id")
        model_fields_set.add("description")
        model_fields_set.add("image_url")
        for key, value in kwargs.items():
            if key in model_fields_set:
                model_fields[key] = value
            else:
                metadata_fields[key] = value

        # Normalize and validate the team name before delegating to the base update logic.
        # This ensures that business rule violations raise ValueError instead of being
        # converted into HTTP exceptions by the abstract manager layer, allowing the
        # calling code and tests to handle them consistently.
        if "name" in model_fields:
            name = model_fields["name"]
            if name is not None:
                normalized_name = name.strip()
                if not normalized_name:
                    raise ValueError("Team name cannot be empty")
                model_fields["name"] = normalized_name

        # Update the team
        team = super().update(id, **model_fields)

        # Update metadata if provided
        if metadata_fields and team:
            existing_metadata = self.team_metadata.list(team_id=id)
            existing_metadata_dict = {item.key: item for item in existing_metadata}

            for key, value in metadata_fields.items():
                if key in existing_metadata_dict:
                    # Update existing metadata
                    self.team_metadata.update(
                        id=existing_metadata_dict[key].id,
                        value=str(value),
                    )
                else:
                    # Create new metadata
                    self.team_metadata.create(
                        team_id=id,
                        key=key,
                        value=str(value),
                    )

        return team

    def get_metadata(self) -> Dict[str, str]:
        """Get all metadata for the target team (via metadata extension)."""
        if not self.target_team_id:
            raise HTTPException(status_code=400, detail="Team ID is required")
        # Reuse the team manager factory so we get the per-team filtered view.
        factory = _metadata_hooks["team_manager_factory"]
        if factory is None:
            return {}
        with factory(
            requester_id=self.requester.id,
            target_team_id=self.target_team_id,
            model_registry=self.model_registry,
        ) as mgr:
            results = mgr.search({"team_id": {"value": self.target_team_id}}) or []
            return {row.key: row.value for row in results}

    def get_team_users(
        self, id: str, include: Optional[List[str]] = None
    ) -> Dict[str, List[Any]]:
        """GET /v1/team/{id}/user — the team's memberships, each with its
        ``user`` and ``role``; ``?include=team`` adds the team."""
        memberships = self.user_teams.list(team_id=id)
        return {
            "user_teams": self.user_teams.embed_related(
                memberships, {"user", "role", *(include or [])}
            )
        }

    def patch_role(self, team_id: str, user_id: str, body: Dict[str, Any]):
        """Update a user's role within a team (custom route method)"""
        return self.user_teams.patch_role(user_id=user_id, team_id=team_id, body=body)

    def remove_member(self, team_id: str, user_id: str) -> None:
        """DELETE /v1/team/{team_id}/user/{user_id}."""
        self.user_teams.remove_member(team_id=team_id, user_id=user_id)

    def revoke_all_invitations(self, team_id: str):
        """Revoke all invitations for a team (nested custom route method)"""
        # Get all invitations for the team
        invitations = self.invitations.list(team_id=team_id)
        invitation_ids = [
            inv.id if hasattr(inv, "id") else inv["id"] for inv in invitations
        ]

        if invitation_ids:
            self.invitations.batch_delete(ids=invitation_ids)

        return {
            "message": f"Revoked {len(invitation_ids)} invitations for team {team_id}"
        }


# Unified Metadata Model
# MetadataModel/Manager moved to extension `metadata` (Scope #3).
# Canonical home: zephyrex.extensions.metadata.BLL_Metadata
# Core access goes through `_metadata_hooks` registered via `register_metadata_hooks`.


TeamModel.Manager = TeamManager
