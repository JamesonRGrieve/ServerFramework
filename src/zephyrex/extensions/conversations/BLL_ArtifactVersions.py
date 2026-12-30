# SPDX-License-Identifier: AGPL-3.0-or-later
"""The versions of a conversation's files.

Every text an artifact has had is a version, numbered from 1: the server
writes one when an artifact is made with content and each time its content
changes, with the change and never apart from it. Whoever reads the artifact
reads its versions, and nobody writes them. Going back to one is saving its
content on the artifact again, which makes the newest version.

An older version can be deleted, by whoever wrote it or whoever may delete the
file: a secret pasted in and taken out again would stay readable in it. Its
text is wiped, not only hidden, and its number is not used again. The newest
version is the file as it is, and stays.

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
from sqlalchemy import update as sql_update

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
from zephyrex.lib.RecordTarget import can_edit
from zephyrex.lib.ValidationErrors import field_error
from zephyrex.logic.AbstractLogicManager import (
    AbstractBLLManager,
    ApplicationModel,
    ModelMeta,
    UpdateMixinModel,
)
from zephyrex.logic.AbstractLogicManager.ownership import server_side
from zephyrex.logic.BLL_Auth import UserModel
from zephyrex.logic.RootAccess import create_as, db_for, root_id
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
    (``keep_version``); deleted, but for the newest, by its author or whoever
    may delete the artifact."""

    _model = ArtifactVersionModel

    prefix: ClassVar[Optional[str]] = "/v1/artifact-version"
    tags: ClassVar[Optional[List[str]]] = ["Artifacts"]
    auth_type: ClassVar[AuthType] = AuthType.JWT
    routes_to_register: ClassVar[Optional[List[RouteType]]] = [
        RouteType.GET,
        RouteType.LIST,
        RouteType.DELETE,
    ]

    def _may_delete(self, version: ArtifactVersionModel) -> bool:
        """The version's author, while they may change files there, and whoever
        may delete the file; no one an explicit no keeps from deleting."""
        from zephyrex.database.StaticPermissions import (
            PermissionType,
            record_denied,
            user_has_permission,
        )

        asker = str(self.requester.id)
        if server_side(asker):
            return True
        registry = self.model_registry
        artifacts = db_for(ArtifactModel, registry)
        base = registry.DB.manager.Base
        artifact_id = str(version.artifact_id)
        with registry.DB.manager._get_db_session() as session:
            if record_denied(
                asker, self.DB, str(version.id), session, base, PermissionType.DELETE
            ):
                return False
            if user_has_permission(
                asker,
                artifacts,
                artifact_id,
                session,
                PermissionType.DELETE,
                declarative_base=base,
            ):
                return True
            conversation_id = (
                session.query(artifacts.conversation_id)
                .filter(artifacts.id == artifact_id)
                .scalar()
            )
        return version.user_id == asker and can_edit(
            registry, asker, "conversation", str(conversation_id)
        )

    def delete(self, id: str) -> None:
        version = self.get(id=id)
        if not self._may_delete(version):
            raise HTTPException(
                status_code=403,
                detail="A version is deleted by its author or the file's owner",
            )
        table = self.DB
        manager = self.model_registry.DB.manager
        with manager.unit_of_work():
            if not self.list(
                artifact_id=version.artifact_id,
                filters=[table.number > version.number],
                limit=1,
            ):
                raise HTTPException(
                    status_code=409,
                    detail="The newest version is the file as it is: change the "
                    "file first",
                )
            # Whether they may is checked above. The database lets only a
            # row's creator delete it, so it goes as ROOT, and says who asked.
            table.delete(
                requester_id=root_id(), model_registry=self.model_registry, id=id
            )
            with manager._get_db_session() as session:
                session.execute(
                    sql_update(table.__table__)
                    .where(table.__table__.c.id == str(id))
                    .values(
                        content="",
                        deleted_by_user_id=str(self.requester.id),
                        updated_at=table.__table__.c.updated_at,
                    )
                )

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
        if since is None:
            # The one before it that is still there.
            found = self.list(
                artifact_id=version.artifact_id,
                filters=[self.DB.number < version.number],
                sort_by="number",
                sort_order="desc",
                limit=1,
            )
        else:
            found = self.list(artifact_id=version.artifact_id, number=since)
            if not found and since != 0:
                raise field_error(("query", "since"), "This file has no such version")
        before: Optional[ArtifactVersionModel] = found[0] if found else None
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
