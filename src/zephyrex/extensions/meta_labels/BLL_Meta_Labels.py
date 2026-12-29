# SPDX-License-Identifier: AGPL-3.0-or-later
"""Polymorphic label/tag attachment BLL.

Replaces the original per-entity join tables (``AgentLabel``,
``PromptLabel``, ``ChainLabel``, …) with a single polymorphic
``LabelLinkModel`` row keyed by ``(target_type, target_id)``. The
deduplication of join tables is documented in the audit and reduces this
extension to two tables instead of seven.

Convenience routes:
* POST /v1/labels/{label_id}/attach/{target_type}/{target_id}
* DELETE /v1/labels/{label_id}/attach/{target_type}/{target_id}

These wrap CRUD on ``LabelLinkModel`` with the polymorphic shape so
clients don't have to construct the link row by hand.

A link is made only with a label its maker can see, onto a record its
maker can edit (``lib.RecordTarget``, the record's own manager deciding),
by either route: anyone else gets the same 404 as for a label or record
that isn't there. ``label_id`` is a foreign key to ``labels``.

Pattern reference: ``metadata/BLL_Metadata.py`` (parallel polymorphic
key/value attachment) and ``auth_invitations/BLL_Invitations.py``.
"""

from typing import Any, ClassVar, List, Optional, Type

from fastapi import HTTPException
from pydantic import BaseModel, Field

from zephyrex.lib.CustomRoute import ExposeIn, custom_route
from zephyrex.lib.Preconditions import expect_route_record
from zephyrex.lib.RecordTarget import can_edit
from zephyrex.pydantic2.fastapi import AuthType, RouterMixin
from zephyrex.logic.AbstractLogicManager import (
    AbstractBLLManager,
    ApplicationModel,
    ModelMeta,
    StringSearchModel,
    UpdateMixinModel,
)


class LabelModel(
    ApplicationModel,
    UpdateMixinModel,
    metaclass=ModelMeta,
):
    """A label/tag the system can attach to other entities."""

    Manager: ClassVar[Type["LabelManager"]] = None  # type: ignore[assignment]
    name: str = Field(..., description="Lowercase kebab-case identifier")
    description: Optional[str] = Field(None, description="Optional description")
    color: Optional[str] = Field(None, description="Optional display colour")

    table_comment: ClassVar[str] = "Polymorphic label catalog"

    class Create(BaseModel):
        name: str
        description: Optional[str] = None
        color: Optional[str] = None

    class Update(BaseModel):
        description: Optional[str] = None
        color: Optional[str] = None

    class Search(ApplicationModel.Search, UpdateMixinModel.Search):
        name: Optional[StringSearchModel] = None


class LabelLinkModel(
    ApplicationModel,
    UpdateMixinModel,
    LabelModel.Reference,
    metaclass=ModelMeta,
):
    """An attachment of a ``LabelModel`` to another entity."""

    Manager: ClassVar[Type["LabelLinkManager"]] = None  # type: ignore[assignment]
    target_type: str = Field(
        ..., description="Logical type name of the labelled entity"
    )
    target_id: str = Field(..., description="ID of the labelled entity")
    agent_id: Optional[str] = Field(
        None,
        description="Set by the server: the agent that put the label there; "
        "none: a person",
    )

    table_comment: ClassVar[str] = (
        "Polymorphic label attachment; dedupes the legacy AgentLabel/"
        "PromptLabel/ChainLabel/... join tables"
    )

    class Create(BaseModel):
        label_id: str
        target_type: str
        target_id: str

    class Update(BaseModel):
        pass

    class Search(ApplicationModel.Search, UpdateMixinModel.Search):
        label_id: Optional[StringSearchModel] = None
        target_type: Optional[StringSearchModel] = None
        target_id: Optional[StringSearchModel] = None


class LabelAttachRequest(BaseModel):
    """Body shape for label-attach is empty; everything comes from the path."""

    pass


class LabelAttachResponse(BaseModel):
    label_id: str
    target_type: str
    target_id: str
    link_id: str
    attached: bool = True


class LabelDetachResponse(BaseModel):
    label_id: str
    target_type: str
    target_id: str
    detached: bool


class LabelManager(AbstractBLLManager, RouterMixin):
    _model = LabelModel
    prefix: ClassVar[Optional[str]] = "/v1/labels"
    tags: ClassVar[Optional[List[str]]] = ["Labels"]
    auth_type: ClassVar[AuthType] = AuthType.JWT

    def _visible_links(
        self, label_id: str, target_type: str, target_id: str
    ) -> List[LabelLinkModel]:
        """The requester's view of the links between a label and a target:
        a link they cannot read is neither returned nor told apart from
        none."""
        LinkDB = LabelLinkModel.DB(self.model_registry.DB.manager.Base)
        return (
            LinkDB.list(
                requester_id=self.requester.id,
                model_registry=self.model_registry,
                filters=[
                    LinkDB.label_id == label_id,
                    LinkDB.target_type == target_type,
                    LinkDB.target_id == target_id,
                ],
                return_type="dto",
                override_dto=LabelLinkModel,
            )
            or []
        )

    def _attach(self, label_id: str, target_type: str, target_id: str) -> str:
        """Idempotently link ``label_id`` to ``(target_type, target_id)``:
        a label the requester can read, onto a record they can edit."""
        require_attachable(
            self.model_registry,
            str(self.requester.id),
            label_id,
            target_type,
            target_id,
        )
        existing = self._visible_links(label_id, target_type, target_id)
        if existing:
            return existing[0].id
        link: LabelLinkModel = LabelLinkManager(
            requester_id=self.requester.id, model_registry=self.model_registry
        ).create(label_id=label_id, target_type=target_type, target_id=target_id)
        return str(link.id)

    def _detach(self, label_id: str, target_type: str, target_id: str) -> bool:
        existing = self._visible_links(label_id, target_type, target_id)
        if not existing:
            return False
        # The route names the link by its label and target; it is held to
        # the link row's version, answered as the requester sees it. The
        # link goes through its manager, so its checks and hooks run as for
        # DELETE /v1/label-links/{id}.
        links = LabelLinkManager(
            requester_id=self.requester.id, model_registry=self.model_registry
        )
        for row in existing:
            with expect_route_record(links, row.id):
                links.delete(id=row.id)
        return True

    @custom_route(
        method="POST",
        path="/{label_id}/attach/{target_type}/{target_id}",
        input_model=LabelAttachRequest,
        output_model=LabelAttachResponse,
        authentication_type="jwt",
        openapi_tags=("Labels",),
        summary="Attach a label to an entity (polymorphic)",
        expose_in=(ExposeIn.REST, ExposeIn.SDK),
    )
    def attach_route(
        self,
        label_id: str,
        target_type: str,
        target_id: str,
        body: LabelAttachRequest,
    ) -> LabelAttachResponse:
        del body
        link_id = self._attach(label_id, target_type, target_id)
        return LabelAttachResponse(
            label_id=label_id,
            target_type=target_type,
            target_id=target_id,
            link_id=link_id,
        )

    @custom_route(
        method="DELETE",
        path="/{label_id}/attach/{target_type}/{target_id}",
        output_model=LabelDetachResponse,
        authentication_type="jwt",
        openapi_tags=("Labels",),
        summary="Detach a label from an entity (polymorphic)",
        expose_in=(ExposeIn.REST, ExposeIn.SDK),
    )
    def detach_route(
        self, label_id: str, target_type: str, target_id: str
    ) -> LabelDetachResponse:
        detached = self._detach(label_id, target_type, target_id)
        return LabelDetachResponse(
            label_id=label_id,
            target_type=target_type,
            target_id=target_id,
            detached=detached,
        )


class LabelLinkManager(AbstractBLLManager, RouterMixin):
    _model = LabelLinkModel
    prefix: ClassVar[Optional[str]] = "/v1/label-links"
    tags: ClassVar[Optional[List[str]]] = ["Labels"]
    auth_type: ClassVar[AuthType] = AuthType.JWT

    def create_validation(self, entity: Any) -> None:
        require_attachable(
            self.model_registry,
            str(self.requester.id),
            entity.label_id,
            entity.target_type,
            entity.target_id,
        )


def require_attachable(
    model_registry: Any,
    requester_id: str,
    label_id: str,
    target_type: str,
    target_id: str,
) -> None:
    """A link needs a label the requester can read and a record they can
    edit. Either missing, or not theirs, is the same 404 as for nothing at
    all; a record type no loaded extension serves is a 422."""
    try:
        LabelManager(requester_id=requester_id, model_registry=model_registry).get(
            id=label_id
        )
    except HTTPException as error:
        if error.status_code in (403, 404):
            raise HTTPException(status_code=404, detail="Label not found") from None
        raise
    if not can_edit(model_registry, requester_id, target_type, target_id):
        raise HTTPException(status_code=404, detail="Record not found")


LabelModel.Manager = LabelManager
LabelLinkModel.Manager = LabelLinkManager
