# SPDX-License-Identifier: AGPL-3.0-or-later
"""Canonical ACL/RBAC model and manager (Scope #5 — moved from core).

Owns the per-record `permissions` table and the share/grant manager surface.
The `check_permission` predicate stays in core (`database/StaticPermissions`)
because it is the authorization gate consumed by every BLL operation; this
extension is the opinionated 6-verb (VIEW/EXECUTE/COPY/EDIT/DELETE/SHARE)
ACL shape.

Hooks registered with core when this module is imported (model discovery
imports it for every app that loads ``acl_rbac``) so `StaticPermissions` and
any future caller can resolve the SA model lazily.
"""

from datetime import datetime, timezone
from typing import Any, ClassVar, List, Optional, Self, Type

from fastapi import HTTPException
from pydantic import Field, model_validator

from zephyrex.database.AbstractDatabaseEntity import deleted_on_behalf_of
from zephyrex.database.StaticPermissions import PermissionType
from zephyrex.lib.CustomRoute import ExposeIn, custom_route
from zephyrex.lib.DateTimeUtils import ensure_utc
from zephyrex.lib.Environment import env
from zephyrex.lib.ValidationErrors import field_error
from zephyrex.pydantic2.registry import BaseModel
from zephyrex.pydantic2.fastapi import RouterMixin
from zephyrex.pydantic2.fastapi.types import RouteType
from zephyrex.pydantic2.sqlalchemy.indexes import TableIndex
from zephyrex.logic.AbstractLogicManager import (
    AbstractBLLManager,
    ApplicationModel,
    ModelMeta,
    StringSearchModel,
    UpdateMixinModel,
)
from zephyrex.logic.RootAccess import live_row, live_rows
from zephyrex.logic.BLL_Auth import (
    RoleModel,
    TeamModel,
    UserModel,
)


class PermissionModel(
    ApplicationModel.Optional,
    UpdateMixinModel.Optional,
    UserModel.Reference.Optional,
    TeamModel.Reference.Optional,
    RoleModel.Reference.Optional,
    metaclass=ModelMeta,
):
    Manager: ClassVar[Type["PermissionManager"]] = None  # type: ignore[assignment]
    # team_id is the grantee: sharing with a team one is not in is a grant,
    # held by create_validation to SHARE on the record.
    team_id_names_audience: ClassVar[bool] = True
    resource_type: str = Field(..., description="Type of resource")
    resource_id: str = Field(..., description="ID of the resource")
    can_view: bool = Field(False, description="Whether user/team can view the resource")
    can_execute: bool = Field(
        False, description="Whether user/team can execute the resource"
    )
    can_copy: bool = Field(False, description="Whether user/team can copy the resource")
    can_edit: bool = Field(False, description="Whether user/team can edit the resource")
    can_delete: bool = Field(
        False, description="Whether user/team can delete the resource"
    )
    can_share: bool = Field(
        False, description="Whether user/team can share the resource with others"
    )
    expires_at: Optional[datetime] = Field(None, description="Permission expiration")
    enabled: bool = Field(True, description="Whether the permission is enabled")

    table_comment: ClassVar[str] = (
        "Fine-grained permissions for specific resources and actions"
    )
    create_permission_reference: ClassVar[str] = "resource"

    class Create(
        BaseModel,
        UserModel.Reference.ID.Optional,
        TeamModel.Reference.ID.Optional,
        RoleModel.Reference.ID.Optional,
    ):
        resource_type: str = Field(..., description="Type of resource")
        resource_id: str = Field(..., description="ID of the resource")
        can_view: Optional[bool] = Field(False)
        can_execute: Optional[bool] = Field(False)
        can_copy: Optional[bool] = Field(False)
        can_edit: Optional[bool] = Field(False)
        can_delete: Optional[bool] = Field(False)
        can_share: Optional[bool] = Field(False)

        @model_validator(mode="after")
        def validate_permission_combination(self) -> Self:
            # Case 1: User-specific permission (user_id only)
            if self.user_id and not self.team_id and not self.role_id:
                return self
            # Case 2: Team-specific permission (team_id only)
            if self.team_id and not self.user_id and not self.role_id:
                return self
            # Case 3: Team role-specific permission (team_id and role_id)
            if self.team_id and not self.user_id and self.role_id:
                return self
            # Case 4: System role-specific permission — only allowed when
            # the role itself is team-specific. Cannot validate the role
            # row here (no DB session); manager.create_validation enforces.
            if not self.user_id and not self.team_id and self.role_id:
                raise ValueError("Role must be team-specific when used without team_id")
            if self.user_id and self.role_id:
                raise ValueError("Cannot have both user_id and role_id")
            if self.user_id and self.team_id:
                raise ValueError(
                    "Invalid permission combination: cannot have both user_id and team_id"
                )
            raise ValueError("Invalid permission combination")

    class Update(BaseModel, RoleModel.Reference.ID.Optional):
        can_view: Optional[bool] = Field(None)
        can_execute: Optional[bool] = Field(None)
        can_copy: Optional[bool] = Field(None)
        can_edit: Optional[bool] = Field(None)
        can_delete: Optional[bool] = Field(None)
        can_share: Optional[bool] = Field(None)

    class Search(
        ApplicationModel.Search,
        UserModel.Reference.ID.Search,
        TeamModel.Reference.ID.Search,
        RoleModel.Reference.ID.Search,
    ):
        resource_type: Optional[StringSearchModel] = None
        resource_id: Optional[StringSearchModel] = None
        can_view: Optional[bool] = None
        can_execute: Optional[bool] = None
        can_copy: Optional[bool] = None
        can_edit: Optional[bool] = None
        can_delete: Optional[bool] = None
        can_share: Optional[bool] = None


class PermissionManager(AbstractBLLManager, RouterMixin):
    _model = PermissionModel

    def create_validation(self, entity):
        if entity.user_id:
            # A grant may name only a user the granter can see (a shared live
            # team hierarchy or an explicit grant on that user; ROOT and SYSTEM
            # see everyone), so a known id is no way to reach a stranger. An
            # invisible user is indistinguishable from a missing one. A grant
            # the server makes on its own account (a conversation adding a
            # participant) runs as ROOT.
            user = UserModel.DB(self.model_registry.DB.manager.Base).get(
                requester_id=self.requester.id,
                model_registry=self.model_registry,
                id=entity.user_id,
                allow_nonexistent=True,
            )
            if not user:
                raise HTTPException(status_code=404, detail="User not found")

        if entity.team_id:
            team = TeamModel.DB(self.model_registry.DB.manager.Base).get(
                requester_id=self.requester.id,
                model_registry=self.model_registry,
                id=entity.team_id,
            )
            if not team:
                raise HTTPException(status_code=404, detail="Team not found")

        role = None
        if entity.role_id:
            role = RoleModel.DB(self.model_registry.DB.manager.Base).get(
                requester_id=self.requester.id,
                model_registry=self.model_registry,
                id=entity.role_id,
            )
            if not role:
                raise HTTPException(status_code=404, detail="Role not found")

        if role and not entity.team_id and not entity.user_id:
            if not role.team_id:
                raise ValueError("Role must be team-specific when used without team_id")

    # What a grant is on and who it is for: changing these moves the grant.
    _PLACEMENT = ("resource_type", "resource_id", "role_id")

    def update(self, id: str, **kwargs: Any) -> Any:
        """Changing a grant is managing the record's grants, held to what
        creating one is (``can_manage_permissions``): SHARE on the record,
        and every flag the change sets held by the changer. Updates once
        went through no such check, so the SHARE holder who made a grant
        (its row's owner) could raise it to EDIT or DELETE afterwards. A
        grant cannot be moved to another record or role either: revoke it
        and grant anew, which checks the new place. ROOT and SYSTEM
        manage anything."""
        from zephyrex.database.StaticPermissions import (
            can_manage_permissions,
            granted_flags,
            is_root_id,
            is_server_id,
            is_system_id,
        )

        requester_id = self.requester.id
        if not is_server_id(requester_id):
            grant = self.get(id=id)
            for field in self._PLACEMENT:
                if field in kwargs and str(kwargs[field]) != str(
                    getattr(grant, field, None)
                ):
                    raise HTTPException(
                        status_code=403,
                        detail=(
                            f"A grant's {field} cannot change: revoke it and "
                            "grant anew"
                        ),
                    )
            with self.read_session() as session:
                allowed, reason = can_manage_permissions(
                    requester_id,
                    grant.resource_type,
                    grant.resource_id,
                    session,
                    "update",
                    flags=granted_flags(kwargs),
                    declarative_base=self.model_registry.DB.manager.Base,
                )
            if not allowed:
                raise HTTPException(status_code=403, detail=reason)
        return super().update(id, **kwargs)

    def delete(self, id: str) -> None:
        """Revoking a grant is managing the record's grants: it takes SHARE or
        DELETE on the record (an owner's, ROOT's and SYSTEM's included), or it
        is the grantee giving up their own access. Whoever may delete the
        record may remove it with every grant on it, so a team admin, who may
        delete a team record without holding SHARE, may revoke a grant on it
        (finding 17). Revocation was once only
        row-level DELETE on the grant row, so its creator could revoke it
        after losing SHARE, while another SHARE holder, or the grantee, could
        not. Once allowed, the row is removed with ROOT's authority, since the
        requester may not own it, and stamped as deleted by the requester. Someone who may not revoke learns nothing about a
        grant they cannot see (404). ``batch_delete`` comes through here."""
        from zephyrex.database.AbstractDatabaseEntity import deleted_on_behalf_of
        from zephyrex.database.StaticPermissions import (
            PermissionType,
            can_manage_permissions,
            is_root_id,
            is_server_id,
            is_system_id,
        )

        requester_id = self.requester.id
        if is_server_id(requester_id):
            super().delete(id)
            return
        root_id = env("ROOT_ID")
        grant = PermissionModel.DB(self.model_registry.DB.manager.Base).get(
            requester_id=root_id,
            model_registry=self.model_registry,
            id=id,
            allow_nonexistent=True,
            return_type="db",
        )
        if not grant:
            raise HTTPException(status_code=404, detail="Permission not found")
        if str(grant.user_id or "") != str(requester_id):
            with self.read_session() as session:
                allowed, reason = can_manage_permissions(
                    requester_id,
                    grant.resource_type,
                    grant.resource_id,
                    session,
                    "delete",
                    declarative_base=self.model_registry.DB.manager.Base,
                    gate=(PermissionType.SHARE, PermissionType.DELETE),
                )
            if not allowed:
                self.get(id=id)  # 404 when the requester cannot see the grant
                raise HTTPException(status_code=403, detail=reason)
        with deleted_on_behalf_of(requester_id):
            PermissionManager(
                requester_id=root_id, model_registry=self.model_registry
            ).delete(id)


PermissionModel.Manager = PermissionManager


# ---------------------------------------------------------------------------
# Explicit noes (qq #813).
# ---------------------------------------------------------------------------

DENIAL_NOT_FOUND = "Access denial not found"


class DenialRequest(BaseModel):
    """Who may not do what with which record: one user, one team, or one
    role of one team; at least one level."""

    resource_type: str = Field(..., description="The record's table")
    resource_id: str = Field(..., description="The record's id")
    user_id: Optional[str] = Field(None, description="The user kept out")
    team_id: Optional[str] = Field(None, description="The team kept out")
    role_id: Optional[str] = Field(
        None, description="With team_id: only that team's holders of this role"
    )
    deny_view: bool = Field(
        False, description="May not see the record, nor do anything else with it"
    )
    deny_execute: bool = Field(False, description="May not run it")
    deny_copy: bool = Field(False, description="May not copy it")
    deny_edit: bool = Field(False, description="May not change it")
    deny_delete: bool = Field(False, description="May not delete it")
    deny_share: bool = Field(False, description="May not share it")
    expires_at: Optional[datetime] = Field(
        None, description="When it stops holding; never, if left out"
    )

    @model_validator(mode="after")
    def names_someone_and_something(self) -> Self:
        if bool(self.user_id) == bool(self.team_id):
            raise ValueError("Name a user or a team, one of the two")
        if self.role_id and not self.team_id:
            raise ValueError("A role is denied within a team: name the team too")
        if not any(getattr(self, level.denial_field) for level in PermissionType):
            raise ValueError("Say what is denied: at least one deny_ field")
        if self.expires_at is not None:
            self.expires_at = ensure_utc(self.expires_at).astimezone(timezone.utc)
        return self


class AccessDenialModel(
    ApplicationModel,
    UpdateMixinModel,
    UserModel.Reference.Optional,
    TeamModel.Reference.Optional,
    RoleModel.Reference.Optional,
    metaclass=ModelMeta,
):
    """An explicit no on one record. It beats every grant, share and
    shared-with-everyone rule (``StaticPermissions._denials_kept``), and
    binds neither the record's owner or creator nor its team's admins."""

    Manager: ClassVar[Type["AccessDenialManager"]] = None  # type: ignore[assignment]
    team_id_names_audience: ClassVar[bool] = True
    resource_type: str = Field(..., description="The record's table")
    resource_id: str = Field(..., description="The record's id")
    deny_view: bool = Field(False, description="May not see it, nor anything else")
    deny_execute: bool = Field(False, description="May not run it")
    deny_copy: bool = Field(False, description="May not copy it")
    deny_edit: bool = Field(False, description="May not change it")
    deny_delete: bool = Field(False, description="May not delete it")
    deny_share: bool = Field(False, description="May not share it")
    expires_at: Optional[datetime] = Field(None, description="When it stops holding")
    # The row itself is ROOT's, so that its maker holds nothing by it.
    denied_by_user_id: Optional[str] = Field(None, description="Who made it")

    table_comment: ClassVar[str] = "Who may not reach a record, whatever grants it"
    table_indexes: ClassVar[tuple[TableIndex, ...]] = (
        TableIndex(
            name="ix_access_denials_resource",
            columns=("resource_type", "resource_id"),
        ),
    )

    class Create(DenialRequest):
        pass

    class Update(BaseModel):
        """A denial is not changed: remove it and make another."""

    class Search(
        ApplicationModel.Search,
        UserModel.Reference.ID.Search,
        TeamModel.Reference.ID.Search,
        RoleModel.Reference.ID.Search,
    ):
        resource_type: Optional[StringSearchModel] = None
        resource_id: Optional[StringSearchModel] = None


class DenialEntry(BaseModel):
    id: str
    resource_type: str
    resource_id: str
    user_id: Optional[str] = None
    team_id: Optional[str] = None
    role_id: Optional[str] = None
    deny_view: bool
    deny_execute: bool
    deny_copy: bool
    deny_edit: bool
    deny_delete: bool
    deny_share: bool
    expires_at: Optional[datetime] = None
    denied_by_user_id: Optional[str] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None


class DenialList(BaseModel):
    denials: List[DenialEntry]


class DenialRemoved(BaseModel):
    id: str


def _entry(denial: Any) -> DenialEntry:
    return DenialEntry(
        **{name: getattr(denial, name) for name in DenialEntry.model_fields}
    )


class AccessDenialManager(AbstractBLLManager, RouterMixin):
    """Denials are made, listed and removed by whoever may share the record
    in their own right. The table itself is closed to everyone but the
    server, so nothing generic (a list, a search, GraphQL) shows one."""

    _model = AccessDenialModel
    prefix: ClassVar[Optional[str]] = "/v1/access-denial"
    tags: ClassVar[Optional[List[str]]] = ["Access Denials"]
    routes_to_register: ClassVar[Optional[List[RouteType]]] = []

    def _record_class(self, resource_type: str) -> Any:
        """The mapped class of a record that can be denied, or 422."""
        from zephyrex.database.StaticPermissions import (
            _mapped_class_for_table,
            deniable,
        )

        base = self.model_registry.DB.manager.Base
        found = _mapped_class_for_table(base, resource_type)
        if found is None or not deniable(found):
            raise field_error(
                ("resource_type",), "Access to this kind of record cannot be denied"
            )
        return found

    def _require_may_deny(self, resource_type: str, resource_id: str) -> Any:
        """The record's class, if the requester may say who is kept from it:
        SHARE on it, in their own right. What the server shares with
        everyone carries SHARE for everyone, so noes on its records are the
        server's alone. A record they cannot see is 404."""
        from zephyrex.database.StaticPermissions import (
            PermissionResult,
            can_manage_permissions,
            check_permission,
            is_server_id,
        )

        record_cls = self._record_class(resource_type)
        requester_id = str(self.requester.id)
        base = self.model_registry.DB.manager.Base
        with self.read_session() as session:
            record = (
                session.query(record_cls).filter(record_cls.id == resource_id).first()
            )
            if record is None or getattr(record, "deleted_at", None) is not None:
                raise HTTPException(status_code=404, detail="Record not found")
            if is_server_id(requester_id):
                return record_cls
            seen, _ = check_permission(
                requester_id,
                record_cls,
                resource_id,
                session,
                base,
                PermissionType.VIEW,
            )
            if seen != PermissionResult.GRANTED:
                raise HTTPException(status_code=404, detail="Record not found")
            owners = {
                str(getattr(record, name, None) or "")
                for name in ("user_id", "created_by_user_id")
            }
            allowed, _ = can_manage_permissions(
                requester_id,
                resource_type,
                resource_id,
                session,
                "deny",
                declarative_base=base,
            )
        server = {env("ROOT_ID"), env("SYSTEM_ID"), env("TEMPLATE_ID")}
        if not allowed or owners & server:
            raise HTTPException(
                status_code=403,
                detail="Only someone who may share this record says who is kept out",
            )
        return record_cls

    def _require_deniable_person(self, denial: DenialRequest, record_cls: Any) -> None:
        """A denial names someone the requester can see, not themselves (by
        name, team or role: they could not remove it), and not someone it
        could never bind."""
        from zephyrex.database.StaticPermissions import (
            named_with_team,
            unbound_by_denial,
        )

        requester_id = str(self.requester.id)
        base = self.model_registry.DB.manager.Base
        for model, named, missing in (
            (UserModel, denial.user_id, "User not found"),
            (TeamModel, denial.team_id, "Team not found"),
            (RoleModel, denial.role_id, "Role not found"),
        ):
            if named and not model.DB(base).get(
                requester_id=requester_id,
                model_registry=self.model_registry,
                id=named,
                allow_nonexistent=True,
            ):
                raise HTTPException(status_code=404, detail=missing)
        if denial.team_id:
            with self.read_session() as session:
                shut_out = named_with_team(
                    requester_id, denial.team_id, denial.role_id, session, base
                ) and not unbound_by_denial(
                    requester_id, record_cls, denial.resource_id, session, base
                )
            if shut_out:
                raise field_error(
                    ("team_id",), "This would shut you out too: you are in that team"
                )
            return
        if denial.user_id == requester_id:
            raise field_error(("user_id",), "You cannot shut yourself out")
        with self.read_session() as session:
            unbound = unbound_by_denial(
                str(denial.user_id), record_cls, denial.resource_id, session, base
            )
        if unbound:
            raise field_error(
                ("user_id",), "The record's owner and its team's admins keep access"
            )

    def create(self, **kwargs: Any) -> Any:
        if "entities" in kwargs:
            each = kwargs.pop("entities") or []
            return [self.create(**{**kwargs, **fields}) for fields in each]
        # Named even when empty, or the row would name its writer.
        kwargs.setdefault("user_id", None)
        maker = str(self.requester.id)
        if maker == str(env("ROOT_ID")):
            return super().create(**kwargs)
        denial = DenialRequest(
            **{k: v for k, v in kwargs.items() if k in DenialRequest.model_fields}
        )
        record_cls = self._require_may_deny(denial.resource_type, denial.resource_id)
        self._require_deniable_person(denial, record_cls)
        root = AccessDenialManager.as_root(self.model_registry)
        with root.trusted_fields("denied_by_user_id"):
            return root.create(**denial.model_dump(), denied_by_user_id=maker)

    def create_validation(self, entity: Any) -> None:
        self._require_may_deny(entity.resource_type, entity.resource_id)

    def update(self, id: str, **kwargs: Any) -> Any:
        raise HTTPException(
            status_code=405, detail="A denial is not changed: remove it, make another"
        )

    def delete(self, id: str) -> None:
        """Removed by whoever may make one on that record, but never by
        someone it names, or it would keep nobody out who may share."""
        from zephyrex.database.StaticPermissions import (
            is_root_id,
            is_server_id,
            named_by_denial,
            unbound_by_denial,
        )

        requester_id = str(self.requester.id)
        if is_root_id(requester_id):
            super().delete(id)
            return
        denial: Any = live_row(
            AccessDenialModel, self.model_registry, where=lambda db: [db.id == id]
        )
        if denial is None:
            raise HTTPException(status_code=404, detail=DENIAL_NOT_FOUND)
        if not is_server_id(requester_id):
            try:
                record_cls = self._require_may_deny(
                    denial.resource_type, denial.resource_id
                )
            except HTTPException as refused:
                if refused.status_code == 403:
                    raise
                raise HTTPException(status_code=404, detail=DENIAL_NOT_FOUND) from None
            base = self.model_registry.DB.manager.Base
            with self.read_session() as session:
                bound = named_by_denial(
                    requester_id, id, session, base
                ) and not unbound_by_denial(
                    requester_id, record_cls, denial.resource_id, session, base
                )
            if bound:
                raise HTTPException(
                    status_code=403, detail="This denial names you: ask someone else"
                )
        with deleted_on_behalf_of(requester_id):
            AccessDenialManager.as_root(self.model_registry).delete(id)

    @custom_route(
        method="POST",
        path="",
        input_model=DenialRequest,
        output_model=DenialEntry,
        authentication_type="jwt",
        openapi_tags=("Access Denials",),
        summary="Keep a user, a team or a team's role from a record",
        description=(
            "Beats every grant and share they have or are given later. The "
            "record's owner, whoever created it and its team's admins keep "
            "their access. A no to seeing it is a no to everything. Public "
            "links to a record are open to anyone who has them, so remove "
            "those too."
        ),
        expose_in=(ExposeIn.REST, ExposeIn.SDK),
    )
    def deny_route(self, body: DenialRequest) -> DenialEntry:
        return _entry(self.create(**body.model_dump()))

    @custom_route(
        method="GET",
        path="/{resource_type}/{resource_id}",
        output_model=DenialList,
        authentication_type="jwt",
        openapi_tags=("Access Denials",),
        summary="Who is kept from a record, for those who may share it",
        expose_in=(ExposeIn.REST, ExposeIn.SDK),
    )
    def denials_route(self, resource_type: str, resource_id: str) -> DenialList:
        self._require_may_deny(resource_type, resource_id)
        rows = live_rows(
            AccessDenialModel,
            self.model_registry,
            where=lambda db: [
                db.resource_type == resource_type,
                db.resource_id == resource_id,
            ],
        )
        rows.sort(key=lambda row: (str(row.created_at or ""), str(row.id)))
        return DenialList(denials=[_entry(row) for row in rows])

    @custom_route(
        method="DELETE",
        path="/{access_denial_id}",
        output_model=DenialRemoved,
        authentication_type="jwt",
        openapi_tags=("Access Denials",),
        summary="Remove a denial: what they were granted holds again",
        expose_in=(ExposeIn.REST, ExposeIn.SDK),
    )
    def remove_route(self, access_denial_id: str) -> DenialRemoved:
        self.delete(id=access_denial_id)
        return DenialRemoved(id=access_denial_id)


AccessDenialModel.Manager = AccessDenialManager


# ---------------------------------------------------------------------------
# Hook registration (Scope #5).
# ---------------------------------------------------------------------------


def _permission_db_class(declarative_base):
    return PermissionModel.DB(declarative_base)


def _denial_db_class(declarative_base):
    return AccessDenialModel.DB(declarative_base)


def _create_permission(
    *,
    resource_type,
    resource_id,
    user_id=None,
    team_id=None,
    role_id=None,
    can_view=False,
    can_execute=False,
    can_copy=False,
    can_edit=False,
    can_delete=False,
    can_share=False,
    requester_id=None,
    model_registry=None,
):
    with PermissionManager(
        requester_id=requester_id or env("ROOT_ID"),
        model_registry=model_registry,
    ) as mgr:
        return mgr.create(
            resource_type=resource_type,
            resource_id=resource_id,
            user_id=user_id,
            team_id=team_id,
            role_id=role_id,
            can_view=can_view,
            can_execute=can_execute,
            can_copy=can_copy,
            can_edit=can_edit,
            can_delete=can_delete,
            can_share=can_share,
        )


try:
    from zephyrex.logic.BLL_Auth import register_acl_hooks

    register_acl_hooks(
        permission_db_class=_permission_db_class,
        denial_db_class=_denial_db_class,
        create_permission=_create_permission,
    )
except ImportError:
    pass


__all__ = [
    "AccessDenialManager",
    "AccessDenialModel",
    "PermissionManager",
    "PermissionModel",
]
