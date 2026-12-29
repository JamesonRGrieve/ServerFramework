# SPDX-License-Identifier: AGPL-3.0-or-later
"""Comments on a section of a conversation's file.

A comment is about some lines of one version of the file (see
``BLL_ArtifactVersions``), and stays about them: a later version may move or
drop those lines, and ``/v1/artifact-version/{id}/difference`` says how.
Whoever can read the conversation reads its files' comments and may write
one, as themselves. Its author alone rewrites or deletes it; anyone who may
write there marks it resolved, or not."""

from typing import Any, ClassVar, List, Optional

from fastapi import HTTPException
from pydantic import Field

from zephyrex.extensions.conversations.BLL_ArtifactVersions import (
    ArtifactVersionManager,
    checked_lines,
)
from zephyrex.extensions.conversations.BLL_Conversations import ArtifactModel
from zephyrex.lib.ValidationErrors import field_error
from zephyrex.logic.AbstractLogicManager import (
    AbstractBLLManager,
    ApplicationModel,
    ModelMeta,
    StringSearchModel,
    UpdateMixinModel,
)
from zephyrex.logic.AbstractLogicManager.ownership import (
    each_created,
    owned_by,
    server_side,
)
from zephyrex.logic.BLL_Auth import UserModel
from zephyrex.pydantic2.fastapi import AuthType, RouterMixin
from zephyrex.pydantic2.registry import BaseModel

MAX_COMMENT = 10_000


class ArtifactCommentModel(
    ApplicationModel,
    UpdateMixinModel,
    ArtifactModel.Reference,
    UserModel.Reference.Optional,
    metaclass=ModelMeta,
):
    content: str = Field(..., description="What the comment says")
    number: int = Field(..., description="The version of the file it is about")
    first_line: int = Field(..., description="The section's first line, from 1")
    last_line: int = Field(..., description="The section's last line")
    resolved: bool = Field(False, description="Whether it is dealt with")

    table_comment: ClassVar[str] = "Comments on a section of a conversation's file"
    permission_references: ClassVar[List[str]] = ["artifact"]

    class Create(
        BaseModel, ArtifactModel.Reference.ID, UserModel.Reference.ID.Optional
    ):
        content: str = Field(
            ..., min_length=1, max_length=MAX_COMMENT, description="What it says"
        )
        number: int = Field(..., description="The version of the file it is about")
        first_line: int = Field(..., description="The section's first line, from 1")
        last_line: int = Field(..., description="The section's last line")

    class Update(BaseModel):
        content: Optional[str] = Field(
            None, min_length=1, max_length=MAX_COMMENT, description="What it says"
        )
        resolved: Optional[bool] = Field(None, description="Whether it is dealt with")

    class Search(
        ApplicationModel.Search,
        UpdateMixinModel.Search,
        ArtifactModel.Reference.ID.Search,
        UserModel.Reference.ID.Search,
    ):
        content: Optional[StringSearchModel] = None
        number: Optional[int] = None
        resolved: Optional[bool] = None


class ArtifactCommentManager(AbstractBLLManager, RouterMixin):
    _model = ArtifactCommentModel

    prefix: ClassVar[Optional[str]] = "/v1/artifact-comment"
    tags: ClassVar[Optional[List[str]]] = ["Artifacts"]
    auth_type: ClassVar[AuthType] = AuthType.JWT

    def create_validation(self, entity: Any) -> None:
        versions = ArtifactVersionManager(
            requester_id=self.requester.id, model_registry=self.model_registry
        ).list(artifact_id=entity.artifact_id, number=entity.number)
        if not versions:
            # The same whether the file is missing or not the requester's to see.
            raise field_error(("body", "number"), "This file has no such version")
        checked_lines(versions[0].content, entity.first_line, entity.last_line)

    def create(self, **kwargs: Any) -> Any:
        return super().create(**each_created(kwargs, owned_by(self.requester.id)))

    def _own(self, id: str) -> None:
        if (
            not server_side(self.requester.id)
            and self.get(id=id).user_id != self.requester.id
        ):
            raise HTTPException(status_code=403, detail="A comment is its author's")

    def update(self, id: str, **kwargs: Any) -> Any:
        if set(kwargs) - {"resolved"}:
            self._own(id)
        return super().update(id, **kwargs)

    def delete(self, id: str) -> None:
        self._own(id)
        super().delete(id)
