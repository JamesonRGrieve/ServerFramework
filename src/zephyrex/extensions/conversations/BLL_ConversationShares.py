# SPDX-License-Identifier: AGPL-3.0-or-later
"""Read-only links to a conversation, for people without an account
(AGInfrastructure #89, AGInteractive #39).

Only a conversation's owner shares it. A share's token is all a reader needs,
so it is shown once, when the share is made, and only its digest is kept. It
is sent in a request's body, never in a URL, which logs and Referer headers
repeat: a client's link should carry it in the fragment (after ``#``).

A reader gets the conversation as a file (``ConversationFile``: names, no ids
or addresses), with the messages posted up to when the share was made. What
is posted later is never shared by it; an edit or a deletion of an earlier
message does show. A share ends when its owner deletes it or its time is up,
and gives nothing while the conversation is deleted or its owner's account is
deleted or inactive. Every refusal is the same 404."""

import secrets
from datetime import datetime
from typing import Any, ClassVar, List, Optional

from fastapi import HTTPException
from pydantic import BaseModel as RouteModel
from pydantic import Field

from zephyrex.extensions.conversations.BLL_Conversations import (
    ConversationManager,
    ConversationModel,
)
from zephyrex.extensions.conversations.ConversationFile import ConversationFile, save
from zephyrex.lib.CustomRoute import ExposeIn, custom_route
from zephyrex.lib.DateTimeUtils import ensure_utc, utc_now
from zephyrex.lib.InboundSecurity import rate_limit
from zephyrex.lib.SecretDigest import secret_digest
from zephyrex.lib.ValidationErrors import field_error
from zephyrex.logic.AbstractLogicManager import (
    AbstractBLLManager,
    ApplicationModel,
    ModelMeta,
    UpdateMixinModel,
)
from zephyrex.logic.BLL_Auth import UserModel
from zephyrex.logic.RootAccess import create_as, live_row
from zephyrex.pydantic2.fastapi import AuthType, RouterMixin
from zephyrex.pydantic2.fastapi.types import RouteType
from zephyrex.pydantic2.registry import BaseModel
from zephyrex.pydantic2.sqlalchemy.indexes import TableIndex

TOKEN_BYTES = 32
OPEN_RATE_LIMIT = "30/min"


class ConversationShareModel(
    ApplicationModel,
    UpdateMixinModel,
    UserModel.Reference,
    ConversationModel.Reference,
    metaclass=ModelMeta,
):
    token_hash: Optional[str] = Field(
        None, exclude=True, description="SHA-256 digest of the share's token"
    )
    expires_at: Optional[datetime] = Field(
        None, description="When the share ends; none: when it is deleted"
    )

    table_comment: ClassVar[str] = "Read-only links to conversations"
    table_indexes: ClassVar[tuple[TableIndex, ...]] = (
        TableIndex(
            name="ix_conversation_shares_token_hash",
            columns=("token_hash",),
            unique=True,
        ),
    )

    class Create(BaseModel, ConversationModel.Reference.ID):
        expires_at: Optional[datetime] = None

    class Update(BaseModel):
        pass

    class Search(
        ApplicationModel.Search,
        UpdateMixinModel.Search,
        UserModel.Reference.ID.Search,
        ConversationModel.Reference.ID.Search,
    ):
        pass


class ShareConversation(RouteModel):
    conversation_id: str = Field(..., description="A conversation of yours")
    expires_at: Optional[datetime] = Field(
        None, description="When the share ends; none: when you delete it"
    )


class ConversationShared(RouteModel):
    id: str = Field(..., description="The share, to delete it by")
    conversation_id: str
    expires_at: Optional[datetime] = None
    token: str = Field(..., description="What a reader needs; never shown again")


class OpenShare(RouteModel):
    token: str = Field(..., min_length=1, max_length=200)


class ConversationShareManager(AbstractBLLManager, RouterMixin):
    """The requester's own shares: made by ``share``, listed, and deleted."""

    _model = ConversationShareModel

    prefix: ClassVar[Optional[str]] = "/v1/conversation/share"
    tags: ClassVar[Optional[List[str]]] = ["Conversation Shares"]
    auth_type: ClassVar[AuthType] = AuthType.JWT
    routes_to_register: ClassVar[Optional[List[RouteType]]] = [
        RouteType.GET,
        RouteType.LIST,
        RouteType.DELETE,
    ]

    def create_validation(self, entity: Any) -> None:
        raise HTTPException(
            status_code=400,
            detail="Share a conversation: POST /v1/conversation/share/new",
        )

    def share(
        self, conversation_id: str, expires_at: Optional[datetime] = None
    ) -> ConversationShared:
        requester_id = str(self.requester.id)
        conversations = ConversationManager(
            requester_id=requester_id, model_registry=self.model_registry
        )
        if conversations.get(id=conversation_id).user_id != requester_id:
            raise HTTPException(
                status_code=403, detail="Only the owner shares a conversation"
            )
        if expires_at is not None and ensure_utc(expires_at) <= utc_now():
            raise field_error(("body", "expires_at"), "This time has passed")
        # One too long to read is refused now, not when a reader opens it.
        save(conversations, conversation_id)
        token = secrets.token_urlsafe(TOKEN_BYTES)
        row = create_as(
            ConversationShareModel,
            self.model_registry,
            requester_id,
            conversation_id=conversation_id,
            user_id=requester_id,
            token_hash=secret_digest(token),
            expires_at=expires_at,
        )
        return ConversationShared(
            id=row.id,
            conversation_id=conversation_id,
            expires_at=expires_at,
            token=token,
        )

    def open(self, token: str) -> ConversationFile:
        """What ``token`` shares, read as its owner may read it now."""
        refused = HTTPException(status_code=404, detail="Nothing is shared here")
        share = live_row(
            ConversationShareModel,
            self.model_registry,
            where=lambda db: [db.token_hash == secret_digest(token)],
        )
        if share is None or (
            share.expires_at is not None and ensure_utc(share.expires_at) <= utc_now()
        ):
            raise refused
        owner = live_row(
            UserModel,
            self.model_registry,
            where=lambda db: [db.id == share.user_id, db.active.is_(True)],
        )
        if owner is None:
            raise refused
        conversations = ConversationManager(
            requester_id=share.user_id, model_registry=self.model_registry
        )
        try:
            return save(conversations, share.conversation_id, until=share.created_at)
        except HTTPException as error:
            if error.status_code in (403, 404):
                raise refused from None
            raise

    @custom_route(
        method="POST",
        path="/new",
        input_model=ShareConversation,
        output_model=ConversationShared,
        status_code=201,
        authentication_type="jwt",
        openapi_tags=("Conversation Shares",),
        summary="Share a conversation of yours by link; its token is shown once",
        expose_in=(ExposeIn.REST, ExposeIn.SDK),
    )
    def share_route(self, body: ShareConversation) -> ConversationShared:
        return self.share(body.conversation_id, body.expires_at)

    @custom_route(
        method="POST",
        path="/open",
        input_model=OpenShare,
        output_model=ConversationFile,
        authentication_type="none",
        openapi_tags=("Conversation Shares",),
        summary="Read a shared conversation by its token, without an account",
        expose_in=(ExposeIn.REST, ExposeIn.SDK),
    )
    @rate_limit(OPEN_RATE_LIMIT, scope="(ip, endpoint)")
    def open_route(self, body: OpenShare) -> ConversationFile:
        return self.open(body.token)
