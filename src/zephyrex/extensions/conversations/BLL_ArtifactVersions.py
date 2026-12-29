# SPDX-License-Identifier: AGPL-3.0-or-later
"""The versions of a conversation's files.

Every text an artifact has had is a version, numbered from 1: the server
writes one when an artifact is made with content and each time its content
changes, with the change and never apart from it. Whoever reads the artifact
reads its versions, and nobody writes them. Going back to one is saving its
content on the artifact again, which makes the newest version.

An artifact changed for the first time since versions came keeps what it held
before as its version 1. A file only named by its ``hosted_path`` has no
content here, and so no versions.

A reader can have a model improve or explain some lines of a version. It is
asked on the instances that reader may use, never the server's own keys, and
its answer is only given back: saving it on the artifact is the reader's."""

from typing import Any, ClassVar, Dict, List, Optional, Tuple

from fastapi import HTTPException
from pydantic import BaseModel as RouteModel
from pydantic import Field
from sqlalchemy import func

from zephyrex.extensions.conversations.ArtifactFiles import Difference, difference
from zephyrex.extensions.conversations.BLL_Conversations import (
    ArtifactManager,
    ArtifactModel,
)
from zephyrex.extensions.conversations.SectionHelp import (
    MAX_SECTION,
    SectionAction,
    question,
    section_of,
    suggested,
)
from zephyrex.lib.CustomRoute import ExposeIn, custom_route
from zephyrex.lib.OffLoop import call_off_loop
from zephyrex.lib.ValidationErrors import field_error
from zephyrex.logic.AbstractLogicManager import (
    AbstractBLLManager,
    ApplicationModel,
    ModelMeta,
    UpdateMixinModel,
)
from zephyrex.logic.BLL_Auth import UserModel
from zephyrex.logic.RootAccess import create_as, db_for
from zephyrex.pydantic2.fastapi import AuthType, RouterMixin
from zephyrex.pydantic2.fastapi.types import RouteType
from zephyrex.pydantic2.registry import BaseModel


class ArtifactVersionModel(
    ApplicationModel,
    UpdateMixinModel,
    ArtifactModel.Reference,
    UserModel.Reference.Optional,
    metaclass=ModelMeta,
):
    number: int = Field(..., description="Which version it is, from 1")
    content: str = Field(..., description="The file's content in this version")
    encrypted: bool = Field(False, description="Whether the content is encrypted")

    table_comment: ClassVar[str] = "Every content a conversation's file has had"
    permission_references: ClassVar[List[str]] = ["artifact"]

    class Create(
        BaseModel, ArtifactModel.Reference.ID, UserModel.Reference.ID.Optional
    ):
        number: int
        content: str
        encrypted: bool = False

    class Update(BaseModel):
        pass

    class Search(
        ApplicationModel.Search,
        UpdateMixinModel.Search,
        ArtifactModel.Reference.ID.Search,
        UserModel.Reference.ID.Search,
    ):
        number: Optional[int] = None


class ArtifactDifference(Difference):
    number: int = Field(..., description="The version shown")
    since: Optional[int] = Field(
        None, description="The version it is compared with; none: an empty file"
    )


class SectionRequest(RouteModel):
    action: SectionAction
    first_line: int = Field(..., description="The section's first line, from 1")
    last_line: int = Field(..., description="The section's last line")
    instruction: Optional[str] = Field(
        None, max_length=2000, description="What the asker wants, in their words"
    )


class SectionAnswer(RouteModel):
    text: str = Field(
        ..., description="improve: the section's new text; explain: the explanation"
    )
    complete: bool = Field(
        ..., description="False when the model was cut off: don't save such a text"
    )
    model: Optional[str] = Field(None, description="The model that answered")


def checked_lines(content: str, first_line: int, last_line: int) -> None:
    """422 unless these are lines of ``content``, the first not after the
    last."""
    count = content.count("\n") + 1
    if not 1 <= first_line <= count:
        raise field_error(("body", "first_line"), f"This is 1-{count}")
    if not first_line <= last_line <= count:
        raise field_error(("body", "last_line"), f"This is {first_line}-{count}")


class ArtifactVersionManager(AbstractBLLManager, RouterMixin):
    """Read by whoever reads the artifact; written by the server alone
    (``keep_version``)."""

    _model = ArtifactVersionModel

    prefix: ClassVar[Optional[str]] = "/v1/artifact-version"
    tags: ClassVar[Optional[List[str]]] = ["Artifacts"]
    auth_type: ClassVar[AuthType] = AuthType.JWT
    routes_to_register: ClassVar[Optional[List[RouteType]]] = [
        RouteType.GET,
        RouteType.LIST,
    ]

    @custom_route(
        method="GET",
        path="/{version_id}/difference",
        output_model=ArtifactDifference,
        authentication_type="jwt",
        openapi_tags=("Artifacts",),
        summary="What a version changed: since the one before it, or since another",
        expose_in=(ExposeIn.REST, ExposeIn.SDK),
    )
    def difference_route(
        self, version_id: str, since: Optional[int] = None
    ) -> ArtifactDifference:
        """``since``: the number of the version to compare with."""
        version = self.get(id=version_id)
        before: Optional[ArtifactVersionModel] = None
        wanted = version.number - 1 if since is None else since
        if wanted != 0:
            found = self.list(artifact_id=version.artifact_id, number=wanted)
            if not found:
                raise field_error(("query", "since"), "This file has no such version")
            before = found[0]
        if version.encrypted or (before is not None and before.encrypted):
            raise field_error(
                ("path", "version_id"), "Encrypted versions can't be compared"
            )
        shown = difference(before.content if before else "", version.content)
        return ArtifactDifference(
            number=version.number,
            since=before.number if before else None,
            **shown.model_dump(),
        )

    def _section(self, version_id: str, body: SectionRequest) -> Tuple[str, Any]:
        """The section asked about, and what to ask the model."""
        version = self.get(id=version_id)
        if version.encrypted:
            raise field_error(
                ("path", "version_id"), "An encrypted version can't be read here"
            )
        checked_lines(version.content, body.first_line, body.last_line)
        parts = section_of(version.content, body.first_line, body.last_line)
        if len(parts[1]) > MAX_SECTION:
            raise field_error(
                ("body", "last_line"), f"A section is at most {MAX_SECTION} characters"
            )
        artifact = ArtifactManager(
            requester_id=self.requester.id, model_registry=self.model_registry
        ).get(id=version.artifact_id)
        return parts[1], question(
            body.action, artifact.relative_path, parts, body.instruction
        )

    @custom_route(
        method="POST",
        path="/{version_id}/section",
        input_model=SectionRequest,
        output_model=SectionAnswer,
        authentication_type="jwt",
        openapi_tags=("Artifacts",),
        summary="Have a model improve or explain some lines; nothing is saved",
        expose_in=(ExposeIn.REST, ExposeIn.SDK),
    )
    async def section_route(
        self, version_id: str, body: SectionRequest
    ) -> SectionAnswer:
        section, messages = await call_off_loop(self._section, version_id, body)
        from zephyrex.extensions.ai.EXT_AI import EXT_AI

        asker = str(self.requester.id)
        answer: Dict[str, Any] = await EXT_AI.chat(
            messages, requester_id=asker, as_user=asker
        )
        text = str((answer.get("message") or {}).get("content") or "")
        if not text.strip():
            raise HTTPException(status_code=502, detail="The model gave no answer")
        return SectionAnswer(
            text=suggested(section, text) if body.action == "improve" else text,
            complete=answer.get("finish_reason") != "length",
            model=answer.get("model"),
        )


def _add(registry: Any, artifact: ArtifactModel, number: int, user_id: Any) -> None:
    author = str(user_id)
    create_as(
        ArtifactVersionModel,
        registry,
        author,
        artifact_id=artifact.id,
        user_id=author,
        number=number,
        content=artifact.content,
        encrypted=bool(artifact.encrypted),
    )


def keep_version(
    registry: Any,
    artifact: ArtifactModel,
    requester_id: str,
    before: Optional[ArtifactModel] = None,
) -> None:
    """Keep ``artifact``'s content as its newest version. ``before``: the
    artifact as it was, whose content becomes version 1 if none was kept.
    Called in the write's own transaction, after it: the artifact's row is
    then held, so two changes at once never take one number."""
    versions = db_for(ArtifactVersionModel, registry)
    with registry.DB.manager._get_db_session() as session:
        last = int(
            session.query(func.max(versions.number))
            .filter(versions.artifact_id == str(artifact.id))
            .scalar()
            or 0
        )
    if last == 0 and before is not None and before.content is not None:
        last = 1
        _add(
            registry,
            before,
            last,
            before.updated_by_user_id or before.created_by_user_id or requester_id,
        )
    if artifact.content is not None:
        _add(registry, artifact, last + 1, requester_id)
