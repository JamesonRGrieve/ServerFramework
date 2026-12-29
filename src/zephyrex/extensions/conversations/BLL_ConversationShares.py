# SPDX-License-Identifier: AGPL-3.0-or-later
"""Read-only links to a conversation, for people without an account
(AGInfrastructure #89, AGInteractive #39).

Only a conversation's owner shares it, and every participant can see that it
is shared and since when (operator, 2026-12-29): ``shared_since``, with the
live feed saying when that changes. A share's token is all a reader needs,
so it is shown once, when the share is made, and only its digest is kept. It
is sent in a request's body, never in a URL, which logs and Referer headers
repeat: a client's link should carry it in the fragment (after ``#``).

A reader gets the conversation as a file (``ConversationFile``: names, no ids
or addresses), with the messages posted up to when the share was made, in the
branch the conversation was on then: its other branches are never shared. What
is written later is never shared by it: a new message is left out, and so is
the text of one edited since; a deleted message is gone.

A share ends when its owner deletes it, when its time is up
(``DEFAULT_DAYS`` unless its owner says otherwise) and for good when the
conversation is deleted; it gives nothing while its owner's account is
deleted or inactive. Every refusal is the same 404. Opening is limited per
address and, as a token can be passed around, per share."""

import secrets
from datetime import datetime, timedelta
from typing import Any, ClassVar, List, Optional

from fastapi import HTTPException
from pydantic import BaseModel as RouteModel
from pydantic import Field

from zephyrex.extensions.conversations.BLL_Conversations import (
    ConversationManager,
    ConversationModel,
    announce,
)
from zephyrex.extensions.conversations.ConversationFile import ConversationFile, save
from zephyrex.lib.CustomRoute import ExposeIn, custom_route
from zephyrex.lib.DateTimeUtils import ensure_utc, utc_now
from zephyrex.lib.InboundSecurity import rate_limit, within_limit
from zephyrex.lib.SecretDigest import secret_digest
from zephyrex.lib.ValidationErrors import field_error
from zephyrex.logic.AbstractLogicManager import (
    AbstractBLLManager,
    ApplicationModel,
    HookContext,
    HookTiming,
    ModelMeta,
    UpdateMixinModel,
    hook_bll,
)
from zephyrex.logic.BLL_Auth import UserModel
from zephyrex.logic.RootAccess import (
    create_as,
    live_row,
    live_rows,
    root_delete,
    root_id,
)
from zephyrex.pydantic2.fastapi import AuthType, RouterMixin
from zephyrex.pydantic2.fastapi.types import RouteType
from zephyrex.pydantic2.registry import BaseModel
from zephyrex.pydantic2.sqlalchemy.indexes import TableIndex

TOKEN_BYTES = 32
OPEN_RATE_LIMIT = "30/min"
SHARE_OPENS_PER_MINUTE = 30
MAX_SHARES = 20
DEFAULT_DAYS = 30

# On the conversation's live feed; the id is the conversation's.
SHARE_CREATED = "share.created"
SHARE_DELETED = "share.deleted"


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
    branch_id: Optional[str] = Field(
        None, description="The branch it shares; none: the first line"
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
        None,
        description=f"When the share ends: {DEFAULT_DAYS} days from now if left "
        "out; null: only when you delete it",
    )


class ConversationShared(RouteModel):
    id: str = Field(..., description="The share, to delete it by")
    conversation_id: str
    expires_at: Optional[datetime] = None
    token: str = Field(..., description="What a reader needs; never shown again")


class SharedByLink(RouteModel):
    shared_since: Optional[datetime] = Field(
        None, description="Null: no link to this conversation opens now"
    )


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
        conversation = conversations.get(id=conversation_id)
        if conversation.user_id != requester_id:
            raise HTTPException(
                status_code=403, detail="Only the owner shares a conversation"
            )
        if expires_at is not None and ensure_utc(expires_at) <= utc_now():
            raise field_error(("body", "expires_at"), "This time has passed")
        held = self.DB.count(
            requester_id=root_id(),
            model_registry=self.model_registry,
            filters=[
                self.DB.conversation_id == conversation_id,
                self.DB.deleted_at.is_(None),
                self.DB.expires_at.is_(None) | (self.DB.expires_at > utc_now()),
            ],
        )
        if held >= MAX_SHARES:
            raise HTTPException(
                status_code=409,
                detail=f"This conversation has {MAX_SHARES} shares; delete one first",
            )
        # One too long to read is refused now, not when a reader opens it.
        save(conversations, conversation_id, branch_id=conversation.branch_id)
        token = secrets.token_urlsafe(TOKEN_BYTES)
        row = create_as(
            ConversationShareModel,
            self.model_registry,
            requester_id,
            conversation_id=conversation_id,
            user_id=requester_id,
            token_hash=secret_digest(token),
            expires_at=expires_at,
            branch_id=conversation.branch_id,
        )
        announce(conversation_id, SHARE_CREATED, conversation_id)
        return ConversationShared(
            id=row.id,
            conversation_id=conversation_id,
            expires_at=expires_at,
            token=token,
        )

    def delete(self, id: str) -> None:
        conversation_id = self.get(id=id).conversation_id
        super().delete(id)
        announce(conversation_id, SHARE_DELETED, conversation_id)

    def shared_since(self, conversation_id: str) -> Optional[datetime]:
        """When the oldest share that still opens was made, for whoever can
        read the conversation; None when it has none."""
        ConversationManager(
            requester_id=str(self.requester.id), model_registry=self.model_registry
        ).get(id=conversation_id)
        oldest = live_rows(
            ConversationShareModel,
            self.model_registry,
            where=lambda db: [
                db.conversation_id == conversation_id,
                db.expires_at.is_(None) | (db.expires_at > utc_now()),
            ],
            order_by=[self.DB.created_at],
            limit=1,
        )
        return oldest[0].created_at if oldest else None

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
        if not within_limit(
            f"conversation-share:{share.id}",
            SHARE_OPENS_PER_MINUTE,
            60,
            fail_closed=True,
        ):
            raise HTTPException(
                status_code=429,
                detail="This is being opened too often; try again in a minute",
            )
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
            return save(
                conversations,
                share.conversation_id,
                until=share.created_at,
                branch_id=share.branch_id,
            )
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
        ends = body.expires_at
        if "expires_at" not in body.model_fields_set:
            ends = utc_now() + timedelta(days=DEFAULT_DAYS)
        return self.share(body.conversation_id, ends)

    # Two parts: GET /v1/conversation/share/{id} takes any single one.
    @custom_route(
        method="GET",
        path="/in/{conversation_id}",
        output_model=SharedByLink,
        authentication_type="jwt",
        openapi_tags=("Conversation Shares",),
        summary="Whether a conversation you can read is shared by link, and since when",
        expose_in=(ExposeIn.REST, ExposeIn.SDK),
    )
    def shared_route(self, conversation_id: str) -> SharedByLink:
        return SharedByLink(shared_since=self.shared_since(conversation_id))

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


@hook_bll(ConversationManager.delete, timing=HookTiming.AFTER)
def end_shares_of_a_deleted_conversation(context: HookContext) -> None:
    """For good: restoring the conversation does not share it again."""
    deleted = context.kwargs.get("id") or (context.args[0] if context.args else None)
    if deleted:
        root_delete(
            ConversationShareModel,
            context.manager.model_registry,
            where=lambda db: [db.conversation_id == str(deleted)],
        )
