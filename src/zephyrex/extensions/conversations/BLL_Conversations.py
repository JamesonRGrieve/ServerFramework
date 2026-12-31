# SPDX-License-Identifier: AGPL-3.0-or-later
"""Conversations between users (and their agents): direct messages and
group chats, threaded messages, feedback on messages, and artifacts.

Access follows the conversation. Its owner holds it, and each participant
added is granted view and edit on it (a Permission row), which lets them
read and post. Participants, messages, feedback and artifacts inherit
access from the conversation (``permission_references``).

A message's author is whoever posts it; the author cannot be named by the
caller. Agent messages carry no author and are posted only through
:meth:`MessageManager.create_agent_message`. Only an author edits their
message; an author or the conversation's owner deletes it. Feedback is
likewise its author's. Only the owner deletes a conversation; the owner
removes anyone, and a participant may leave.

A conversation can be followed live (``GET /v1/conversation/{id}/events``):
whoever can read it receives each change to it as a server-sent event, naming
what changed and never its content (``{"type": "message.created", "id": ...}``),
so every message is still read over REST under its own access. Every write
publishes, REST, GraphQL and abilities alike, through the framework's event
bus, so a broker-backed bus carries the events across server processes; an
extension keeping its own records for a conversation announces their changes
on the same feed (``announce``). A
participant who is removed, or a conversation deleted, ends the streams it
closes.

A conversation can go on in another way after any message: a branch (see
``Branches``). It is on one branch at a time, for everyone in it; new messages
go there, and what reads "the conversation" (the abilities, a saved file, a
share) reads that one.

A conversation is saved as a file by anyone who can read it, and loaded as a
new conversation of whoever loads it (see ``ConversationFile``).
"""

import asyncio
import json
import threading
import time
from collections.abc import AsyncIterator, Awaitable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import partial
from typing import (
    Annotated,
    Any,
    Callable,
    ClassVar,
    Coroutine,
    Dict,
    List,
    Optional,
)

import anyio

from fastapi import HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel as RouteModel
from pydantic import Field, model_validator
from sqlalchemy import exists, select, true

from zephyrex.extensions.conversations.ArtifactFiles import (
    StoredFile,
    TreeEntry,
    tree,
)
from zephyrex.extensions.conversations.Branches import CURRENT, shown_in, up_to
from zephyrex.extensions.conversations.ConversationFile import (
    ConversationFile,
    load,
    save,
)
from zephyrex.pydantic2.sqlalchemy.indexes import TableIndex
from zephyrex.lib.CustomRoute import ExposeIn, custom_route
from zephyrex.lib.Environment import env_int
from zephyrex.lib.EventStream import event_stream
from zephyrex.lib.FileFields import FileField
from zephyrex.lib.Logging import logger
from zephyrex.lib.OffLoop import call_off_loop
from zephyrex.lib.Preconditions import expect_route_record
from zephyrex.lib.RecordTarget import can_edit
from zephyrex.lib.Rooms import room_of
from zephyrex.logic.AbstractLogicManager import (
    AbstractBLLManager,
    ApplicationModel,
    ModelMeta,
    NameMixinModel,
    ParentMixinModel,
    StringSearchModel,
    UpdateMixinModel,
    _cache_sync_run,
)
from zephyrex.logic.AbstractLogicManager.ownership import (
    created_records,
    each_created,
    owned_by,
    server_side,
)
from zephyrex.logic.BLL_Auth import TeamModel, UserModel
from zephyrex.logic.EventBus import follow, get_event_bus
from zephyrex.logic.RootAccess import root_update
from zephyrex.logic.StreamAccess import still_signed_in
from zephyrex.logic.UserVisibility import require_visible_user
from zephyrex.pydantic2.fastapi import AuthType, RouterMixin
from zephyrex.pydantic2.fastapi.types import RouteType
from zephyrex.pydantic2.registry import BaseModel
from zephyrex.lib.ValidationErrors import field_error

MAX_THREAD_DEPTH = 10
MAX_THREAD_MESSAGES = 1000
MAX_BRANCHES = 200
BRANCHES_STAY = "A branch stays as long as its conversation"
# Messages of a branch one request reads.
MAX_SHOWN = 200
# Files one tree shows, the newest.
MAX_FILES = 1000
# What names a conversation's first line where a branch's id is expected.
FIRST_LINE = "first"

# The live feed's event types.
MESSAGE_CREATED = "message.created"
MESSAGE_UPDATED = "message.updated"
MESSAGE_DELETED = "message.deleted"
# The id is the branch's, or the conversation's for its first line.
BRANCH_SWITCHED = "branch.switched"
PARTICIPANT_REMOVED = "participant.removed"
CONVERSATION_DELETED = "conversation.deleted"
# How often an idle feed sends a comment, so proxies keep it open and a
# vanished client is noticed.
FEED_KEEPALIVE_SECONDS = 15.0
# How often a feed checks that its follower may still read the conversation: a
# share taken back, an explicit no or a sign-out announces nothing to end it.
FEED_ACCESS_RECHECK_SECONDS = 60.0
# How many undelivered events one stream may queue before it is closed as too
# slow to keep up (the client reconnects and reads what it missed over REST).
FEED_QUEUE_SIZE = 256
# How long a write waits for the bus to take its event, and how long live
# updates then pause after the bus failed or timed out.
FEED_PUBLISH_TIMEOUT = 2.0
FEED_PUBLISH_BACKOFF = 30.0
# How many live feeds one user may hold open in a process at once, over all
# their conversations (declared in EXT_Conversations._env). Each holds a
# stream and a queue, so an unbounded number is a way to exhaust memory; one
# past the limit is a 429 until another closes.
FEED_STREAMS_SETTING = "CONVERSATION_FEED_MAX_STREAMS_PER_USER"
DEFAULT_FEED_STREAMS_PER_USER = 8


def _live(table: Any) -> Any:
    """The rows of ``table`` not soft-deleted (all of them, for a table
    with no ``deleted_at``)."""
    deleted_at = getattr(table, "deleted_at", None)
    return true() if deleted_at is None else deleted_at.is_(None)


class ConversationEvent(RouteModel):
    """A change in a conversation, as it crosses the event bus: what changed
    and its id, never its content."""

    conversation_id: str
    type: str
    id: str


@dataclass
class _Listener:
    user_id: str
    queue: "asyncio.Queue[Optional[str]]"
    loop: asyncio.AbstractEventLoop


@dataclass
class ConversationFeed:
    """The feeds open in this process, keyed by conversation. Events reach it
    through the event bus, which hands each to the conversation's streams."""

    _listeners: Dict[str, List[_Listener]] = field(default_factory=dict)
    # Subscribed on the first join; ``follow`` keeps it on the active bus,
    # off any bus swapped out since.
    _following: Any = None

    def _ensure_bus_subscription(self) -> None:
        if self._following is None:
            self._following = follow(ConversationEvent, self.deliver)

    def join(
        self, conversation_id: str, user_id: str
    ) -> "asyncio.Queue[Optional[str]]":
        limit = env_int(FEED_STREAMS_SETTING, DEFAULT_FEED_STREAMS_PER_USER)
        held = sum(
            listener.user_id == user_id
            for listeners in self._listeners.values()
            for listener in listeners
        )
        if held >= limit:
            raise HTTPException(
                status_code=429,
                detail="Too many live feeds open; close one and try again",
            )
        self._ensure_bus_subscription()
        queue: "asyncio.Queue[Optional[str]]" = asyncio.Queue(maxsize=FEED_QUEUE_SIZE)
        self._listeners.setdefault(conversation_id, []).append(
            _Listener(user_id, queue, asyncio.get_running_loop())
        )
        return queue

    def listening(self, conversation_id: str) -> List[str]:
        """The users following the conversation in this process, one per stream."""
        return [
            listener.user_id for listener in self._listeners.get(conversation_id, [])
        ]

    def leave(
        self, conversation_id: str, queue: "asyncio.Queue[Optional[str]]"
    ) -> None:
        listeners = self._listeners.get(conversation_id)
        if listeners is None:
            return
        kept = [listener for listener in listeners if listener.queue is not queue]
        if kept:
            self._listeners[conversation_id] = kept
        else:
            del self._listeners[conversation_id]

    def deliver(self, message: RouteModel) -> None:
        """Hand a bus event to this process's streams on its conversation. A
        broker-backed bus may hand over its own model of the payload."""
        event = (
            message
            if isinstance(message, ConversationEvent)
            else ConversationEvent.model_validate(message.model_dump())
        )
        frame = f"data: {json.dumps({'type': event.type, 'id': event.id})}\n\n"
        for listener in list(self._listeners.get(event.conversation_id, [])):
            ends = event.type == CONVERSATION_DELETED or (
                event.type == PARTICIPANT_REMOVED and listener.user_id == event.id
            )
            try:
                listener.loop.call_soon_threadsafe(
                    self._offer, event.conversation_id, listener, frame, ends
                )
            except RuntimeError:
                # The stream's loop has closed: it is gone.
                self.leave(event.conversation_id, listener.queue)

    def _offer(
        self, conversation_id: str, listener: _Listener, frame: str, ends: bool
    ) -> None:
        if ends:
            # A removed participant hears nothing more, not even why.
            self.leave(conversation_id, listener.queue)
            self._close(listener)
            return
        try:
            listener.queue.put_nowait(frame)
        except asyncio.QueueFull:
            logger.warning(
                "conversations: closing a feed that fell %s events behind",
                FEED_QUEUE_SIZE,
            )
            self.leave(conversation_id, listener.queue)
            self._close(listener)

    @staticmethod
    def _close(listener: _Listener) -> None:
        """Ends a stream: its close marker, making room for it if the queue is full."""
        if listener.queue.full():
            listener.queue.get_nowait()
        listener.queue.put_nowait(None)


FEED = ConversationFeed()


class _Publisher:
    """Publishes feed events from the synchronous managers through the
    framework's sync-to-async bridge (as ``rooms`` does), one at a time, so a
    caller's events reach the bus in the order it announced them. No thread
    or loop of its own: nothing to leak, nothing a forked worker inherits
    half-alive. A write made on a request's worker thread publishes on the
    request's own event loop (the loop its followers' streams run on), not
    on a loop made and thrown away for that one event.

    A missed event costs a live update, never the write. A bus that fails or
    times out is not tried again for ``FEED_PUBLISH_BACKOFF`` seconds (one
    warning), so a dead broker delays one write, not every write; a new bus
    set meanwhile is tried at once."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        # The bus that failed, and until when it is not tried; a bus swapped
        # in meanwhile is tried at once.
        self._paused_bus: Any = None
        self._paused_until = 0.0

    def publish(self, event: ConversationEvent) -> None:
        bus = get_event_bus()
        with self._lock:
            if bus is self._paused_bus and self._clock() < self._paused_until:
                return
        try:
            _on_the_loop(
                lambda: asyncio.wait_for(
                    bus.publish(event), timeout=FEED_PUBLISH_TIMEOUT
                ),
                timeout=FEED_PUBLISH_TIMEOUT + 1,
            )
        except Exception as error:
            with self._lock:
                self._paused_bus = bus
                self._paused_until = self._clock() + FEED_PUBLISH_BACKOFF
            logger.warning(
                "conversations: an event was not published "
                f"({type(error).__name__}: {error}); live updates pause for "
                f"{FEED_PUBLISH_BACKOFF:g}s"
            )


# What ``anyio.from_thread.run`` raises before it runs anything, when this
# thread has no event loop to hand the call to.
_NO_LOOP_TO_BORROW = (anyio.NoEventLoopError, anyio.RunFinishedError)


def _on_the_loop(
    coroutine_of: Callable[[], Coroutine[Any, Any, Any]], timeout: float
) -> Any:
    """Await ``coroutine_of()`` from synchronous code: on the event loop whose
    worker thread this is (a request's sync route or manager call, run
    through the threadpool), else through the framework's bridge (a script,
    or a sync call made on the loop's own thread)."""
    try:
        return anyio.from_thread.run(coroutine_of)
    except _NO_LOOP_TO_BORROW:
        # Not an AnyIO worker thread (or its loop has finished): no loop of
        # the caller's to borrow. Only these: an error from the publish
        # itself is the caller's, and must not publish a second time.
        return _cache_sync_run(coroutine_of(), timeout=timeout)


_PUBLISHER = _Publisher()


def announce(conversation_id: str, type: str, id: str) -> None:
    """Tell the conversation's followers that a record changed: ``type`` names
    what changed (``message.created``, ...) and ``id`` which record. The
    conversation's own messages and memberships announce themselves; an
    extension that keeps its own records for a conversation (a game's chat
    lines, say) announces theirs here, under its own type names, after the
    write. Followers then read the record over that extension's API, under
    its own access."""
    _PUBLISHER.publish(
        ConversationEvent(conversation_id=str(conversation_id), type=type, id=str(id))
    )


def _may_read(model_registry: Any, user_id: str, conversation_id: str) -> bool:
    """Whether the user may read the conversation now, asked afresh: not
    through the request's manager, which the stream outlives."""
    try:
        with ConversationManager(
            requester_id=user_id, model_registry=model_registry
        ) as conversations:
            conversations.get(id=conversation_id)
    except HTTPException as refused:
        if refused.status_code in (401, 403, 404):
            return False
        raise
    return True


async def _follow(
    request: Request,
    conversation_id: str,
    queue: "asyncio.Queue[Optional[str]]",
    may_go_on: Callable[[], Awaitable[bool]],
) -> AsyncIterator[str]:
    try:
        yield ": connected\n\n"
        checked = time.monotonic()
        while True:
            try:
                frame = await asyncio.wait_for(
                    queue.get(), timeout=FEED_KEEPALIVE_SECONDS
                )
            except TimeoutError:
                if await request.is_disconnected():
                    return
                frame = ": keepalive\n\n"
            if frame is None:
                return
            if time.monotonic() - checked >= FEED_ACCESS_RECHECK_SECONDS:
                checked = time.monotonic()
                if not await may_go_on():
                    return
            yield frame
    finally:
        FEED.leave(conversation_id, queue)


class ConversationModel(
    ApplicationModel,
    UpdateMixinModel,
    NameMixinModel.Optional,
    UserModel.Reference.Optional,
    TeamModel.Reference.ID.Optional,
    metaclass=ModelMeta,
):
    description: Optional[str] = Field(
        None, description="Description of the conversation"
    )
    is_group_chat: bool = Field(
        False, description="Whether this conversation is a group chat"
    )
    branch_id: Optional[str] = Field(
        None, description="The branch it is on now; none: the first line"
    )

    table_comment: ClassVar[str] = (
        "Conversations represent structured discussions between users"
    )

    class Create(
        BaseModel,
        NameMixinModel,
        UserModel.Reference.ID.Optional,
        TeamModel.Reference.ID.Optional,
    ):
        description: Optional[str] = Field(
            None, description="Description of the conversation"
        )
        is_group_chat: bool = Field(
            False, description="Whether this conversation is a group chat"
        )

    class Update(BaseModel, NameMixinModel.Optional):
        description: Optional[str] = Field(
            None, description="Description of the conversation"
        )
        is_group_chat: Optional[bool] = Field(
            None, description="Whether this conversation is a group chat"
        )

    class Search(
        ApplicationModel.Search,
        UpdateMixinModel.Search,
        NameMixinModel.Search,
        UserModel.Reference.ID.Search,
        TeamModel.Reference.ID.Search,
    ):
        description: Optional[StringSearchModel] = None
        is_group_chat: Optional[bool] = None


class ConversationUserModel(
    ApplicationModel,
    UpdateMixinModel,
    UserModel.Reference,
    ConversationModel.Reference,
    metaclass=ModelMeta,
):
    favourite: bool = Field(
        False, description="Whether the participant marked it as a favourite"
    )

    table_comment: ClassVar[str] = (
        "Associative entity managing the many-to-many relationship between users and "
        "conversations. Represents a user's participation in a conversation."
    )
    permission_references: ClassVar[List[str]] = ["conversation"]

    class Create(BaseModel, ConversationModel.Reference.ID, UserModel.Reference.ID):
        pass

    class Update(BaseModel):
        favourite: Optional[bool] = Field(None, description="Mark it as a favourite")

    class Search(
        ApplicationModel.Search,
        UpdateMixinModel.Search,
        UserModel.Reference.ID.Search,
        ConversationModel.Reference.ID.Search,
    ):
        favourite: Optional[bool] = None


class ConversationBranchModel(
    ApplicationModel,
    UpdateMixinModel,
    ParentMixinModel.Optional,
    ConversationModel.Reference,
    metaclass=ModelMeta,
):
    """Where a conversation goes on in another way (see ``Branches``).
    ``parent_id`` is the branch it left; none: the first line."""

    after_message_id: Optional[str] = Field(
        None, description="The last message shared with it; none: it shares none"
    )
    after_created_at: Optional[datetime] = Field(
        None, description="When that message was posted"
    )

    table_comment: ClassVar[str] = (
        "Where a conversation goes on in another way after a message"
    )
    permission_references: ClassVar[List[str]] = ["conversation"]

    class Create(BaseModel, ConversationModel.Reference.ID):
        after_message_id: Optional[str] = Field(
            None,
            description="The last message the branch shares; none: it starts afresh",
        )

    class Update(BaseModel):
        pass

    class Search(
        ApplicationModel.Search,
        UpdateMixinModel.Search,
        ParentMixinModel.Search,
        ConversationModel.Reference.ID.Search,
    ):
        after_message_id: Optional[StringSearchModel] = None


class SwitchBranch(RouteModel):
    branch_id: Optional[str] = Field(
        ..., description="A branch of the conversation; null: the first line"
    )


class ConversationMessages(RouteModel):
    branch_id: Optional[str] = Field(None, description="The branch shown")
    messages: List["MessageModel"] = Field(..., description="Oldest first")
    earlier: bool = Field(..., description="Whether there are earlier ones")


class ConversationFiles(RouteModel):
    entries: List[TreeEntry] = Field(
        ..., description="Top to bottom, each folder before what is in it"
    )
    more: bool = Field(..., description="Whether older files were left out")


class ParticipantRequest(RouteModel):
    user_id: str = Field(..., min_length=1, description="The user to add")


class ParticipantRemoved(RouteModel):
    conversation_id: str
    user_id: str


class DirectMessageRequest(RouteModel):
    other_user_id: str = Field(..., description="The other user")
    initial_message: Optional[str] = Field(None, description="A first message")


class DirectMessageResponse(RouteModel):
    conversation: ConversationModel
    message: Optional["MessageModel"] = None


class ConversationManager(AbstractBLLManager, RouterMixin):
    _model = ConversationModel

    prefix: ClassVar[Optional[str]] = "/v1/conversation"
    tags: ClassVar[Optional[List[str]]] = ["Conversations"]
    auth_type: ClassVar[AuthType] = AuthType.JWT
    # A conversation's participants are read as its own nested resource:
    # GET /v1/conversation/{conversation_id}/participants[/{id}], scoped to
    # the conversation and seen as the requester sees memberships. Adding
    # and removing stay the custom routes below, whose rules live in
    # ConversationUserManager (create checks every user named is visible;
    # delete is remove_participant's owner-removes, anyone-leaves).
    nested_resources: ClassVar[Dict[str, Any]] = {
        "participants": {
            "child_resource_name": "participants",
            "manager_property": "conversation_users",
            "child_manager_class": lambda: ConversationUserManager,
            "routes_to_register": ["get", "list"],
        }
    }

    @property
    def messages(self) -> "MessageManager":
        return MessageManager(
            requester_id=self.requester.id, model_registry=self.model_registry
        )

    @property
    def artifacts(self) -> "ArtifactManager":
        return ArtifactManager(
            requester_id=self.requester.id, model_registry=self.model_registry
        )

    @property
    def branches(self) -> "ConversationBranchManager":
        return ConversationBranchManager(
            requester_id=self.requester.id, model_registry=self.model_registry
        )

    def switch_branch(self, conversation_id: str, branch_id: Optional[str]) -> Any:
        """Put the conversation on one of its branches, for everyone in it:
        who may post in it may."""
        self.get(id=conversation_id)
        if not server_side(self.requester.id) and not can_edit(
            self.model_registry,
            str(self.requester.id),
            "conversation",
            conversation_id,
        ):
            raise HTTPException(
                status_code=403, detail="Only who can post here switches branches"
            )
        if branch_id is not None:
            self.branches.require(conversation_id, branch_id)
        root_update(
            ConversationModel, self.model_registry, conversation_id, branch_id=branch_id
        )
        announce(conversation_id, BRANCH_SWITCHED, branch_id or conversation_id)
        return self.get(id=conversation_id)

    @property
    def conversation_users(self) -> "ConversationUserManager":
        return ConversationUserManager(
            requester_id=self.requester.id, model_registry=self.model_registry
        )

    def create_validation(self, entity: Any) -> None:
        if entity.user_id:
            require_visible_user(
                self.model_registry, self.requester.id, str(entity.user_id)
            )

    def create(self, **kwargs: Any) -> Any:
        """A conversation owned by its creator, who is its first participant.
        Agent association is the ``ai_agents`` extension's create hook."""
        result = super().create(**each_created(kwargs, owned_by(self.requester.id)))
        for conversation in created_records(result):
            self.add_participant(
                conversation_id=conversation.id, user_id=conversation.user_id
            )
        return result

    def delete(self, id: str) -> None:
        """Only the owner deletes a conversation."""
        conversation = self.get(id=id)
        if (
            not server_side(self.requester.id)
            and conversation.user_id != self.requester.id
        ):
            raise HTTPException(
                status_code=403, detail="Only the owner deletes a conversation"
            )
        super().delete(id)
        announce(id, CONVERSATION_DELETED, id)

    def add_participant(
        self, conversation_id: str, user_id: str
    ) -> ConversationUserModel:
        """Add ``user_id`` (or return their membership), granting them view
        and edit on the conversation. The requester must be able to edit it
        and to see the user."""
        existing = self.conversation_users.list(
            conversation_id=conversation_id, user_id=user_id
        )
        if existing:
            found: ConversationUserModel = existing[0]
            return found
        added: ConversationUserModel = self.conversation_users.create(
            conversation_id=conversation_id, user_id=user_id
        )
        return added

    def remove_participant(self, conversation_id: str, user_id: str) -> None:
        """The owner removes anyone; a participant may leave."""
        conversation = self.get(id=conversation_id)
        if not server_side(self.requester.id) and self.requester.id not in (
            conversation.user_id,
            user_id,
        ):
            raise HTTPException(
                status_code=403,
                detail="Only the owner removes others from a conversation",
            )
        if user_id == conversation.user_id:
            raise HTTPException(
                status_code=400, detail="The owner cannot leave their conversation"
            )
        memberships = self.conversation_users.list(
            conversation_id=conversation_id, user_id=user_id
        )
        if not memberships:
            raise HTTPException(
                status_code=404,
                detail="User is not a participant in this conversation",
            )
        root = ConversationUserManager.as_root(self.model_registry)
        for membership in memberships:
            # The route names the membership by two ids; it is held to the
            # membership row's version, answered as the requester sees it.
            with expect_route_record(self.conversation_users, membership.id):
                root.delete_row(membership.id)
        _revoke(self.model_registry, conversation_id, user_id)
        announce(conversation_id, PARTICIPANT_REMOVED, user_id)

    def get_participants(self, conversation_id: str) -> List[ConversationUserModel]:
        return self.conversation_users.list(conversation_id=conversation_id)

    def create_direct_message(
        self, other_user_id: str, initial_message: Optional[str] = None
    ) -> Dict[str, Any]:
        """The direct conversation between the requester and
        ``other_user_id``, made if there is none, with ``initial_message``
        posted into it. The requester must see ``other_user_id``; nothing is
        written for a user they cannot."""
        requester_id = self.requester.id
        if other_user_id == requester_id:
            raise field_error(
                ("body", "other_user_id"), "A direct message needs another user"
            )
        require_visible_user(self.model_registry, requester_id, str(other_user_id))
        # The direct conversation whose live members are exactly the pair,
        # found in SQL and read as one row: not every direct conversation
        # either of them is in, nor every member of each.
        memberships = self.conversation_users.DB
        pair = [str(requester_id), str(other_user_id)]

        def member(user_id: str) -> Any:
            return select(memberships.conversation_id).where(
                memberships.user_id == user_id, _live(memberships)
            )

        outsider = exists().where(
            memberships.conversation_id == self.DB.id,
            memberships.user_id.notin_(pair),
            _live(memberships),
        )
        found = self.list(
            is_group_chat=False,
            filters=[
                self.DB.id.in_(member(pair[0])),
                self.DB.id.in_(member(pair[1])),
                ~outsider,
            ],
            limit=1,
        )
        conversation = found[0] if found else None
        if conversation is None:
            conversation = self.create(name="Direct Message", is_group_chat=False)
            self.add_participant(conversation_id=conversation.id, user_id=other_user_id)
        message = None
        if initial_message:
            message = self.messages.create(
                conversation_id=conversation.id, content=initial_message
            )
        return {"conversation": conversation, "message": message}

    @custom_route(
        method="POST",
        path="/{conversation_id}/participants",
        input_model=ParticipantRequest,
        output_model=ConversationUserModel,
        authentication_type="jwt",
        openapi_tags=("Conversations",),
        summary="Add a participant to a conversation",
        expose_in=(ExposeIn.REST, ExposeIn.SDK),
    )
    def add_participant_route(
        self, conversation_id: str, body: ParticipantRequest
    ) -> ConversationUserModel:
        return self.add_participant(conversation_id, body.user_id)

    @custom_route(
        method="DELETE",
        path="/{conversation_id}/participants/{user_id}",
        authentication_type="jwt",
        openapi_tags=("Conversations",),
        summary="Remove a participant from a conversation, or leave it",
        output_model=ParticipantRemoved,
        expose_in=(ExposeIn.REST, ExposeIn.SDK),
    )
    def remove_participant_route(
        self, conversation_id: str, user_id: str
    ) -> ParticipantRemoved:
        self.remove_participant(conversation_id, user_id)
        return ParticipantRemoved(conversation_id=conversation_id, user_id=user_id)

    @custom_route(
        method="POST",
        path="/direct",
        input_model=DirectMessageRequest,
        output_model=DirectMessageResponse,
        authentication_type="jwt",
        openapi_tags=("Conversations",),
        summary="Open (or find) a direct conversation with another user",
        expose_in=(ExposeIn.REST, ExposeIn.SDK),
    )
    def direct_message_route(self, body: DirectMessageRequest) -> DirectMessageResponse:
        return DirectMessageResponse(
            **self.create_direct_message(body.other_user_id, body.initial_message)
        )

    @custom_route(
        method="PUT",
        path="/{conversation_id}/branch",
        input_model=SwitchBranch,
        output_model=ConversationModel,
        authentication_type="jwt",
        openapi_tags=("Conversations",),
        summary="Put a conversation on one of its branches, for everyone in it",
        expose_in=(ExposeIn.REST, ExposeIn.SDK),
    )
    def switch_branch_route(
        self, conversation_id: str, body: SwitchBranch
    ) -> ConversationModel:
        switched: ConversationModel = self.switch_branch(
            conversation_id, body.branch_id
        )
        return switched

    @custom_route(
        method="GET",
        path="/{conversation_id}/messages",
        output_model=ConversationMessages,
        authentication_type="jwt",
        openapi_tags=("Conversations",),
        summary="The last messages of the branch a conversation is on, or of another",
        expose_in=(ExposeIn.REST, ExposeIn.SDK),
    )
    def messages_route(
        self,
        conversation_id: str,
        branch_id: Optional[str] = None,
        before: Optional[str] = None,
        limit: int = 50,
    ) -> ConversationMessages:
        """``branch_id``: ``first`` for the first line; left out, the branch
        the conversation is on. ``before``: a message's id, for the ones
        before it."""
        if not 1 <= limit <= MAX_SHOWN:
            raise field_error(("query", "limit"), f"This is 1-{MAX_SHOWN}")
        shown = self.get(id=conversation_id).branch_id
        if branch_id is not None:
            shown = None if branch_id == FIRST_LINE else branch_id
        found = self.messages.recent(conversation_id, limit + 1, shown, before)
        return ConversationMessages(
            branch_id=shown, messages=found[-limit:], earlier=len(found) > limit
        )

    @custom_route(
        method="GET",
        path="/{conversation_id}/files",
        output_model=ConversationFiles,
        authentication_type="jwt",
        openapi_tags=("Conversations",),
        summary="A conversation's files in their folders, without their content",
        expose_in=(ExposeIn.REST, ExposeIn.SDK),
    )
    def files_route(self, conversation_id: str) -> ConversationFiles:
        return self.artifacts.files(conversation_id)

    @custom_route(
        method="GET",
        path="/{conversation_id}/export",
        output_model=ConversationFile,
        authentication_type="jwt",
        openapi_tags=("Conversations",),
        summary="A conversation as a file, to load again with /import",
        expose_in=(ExposeIn.REST, ExposeIn.SDK),
    )
    def export_route(self, conversation_id: str) -> ConversationFile:
        return save(self, conversation_id)

    @custom_route(
        method="POST",
        path="/import",
        input_model=ConversationFile,
        output_model=ConversationModel,
        status_code=201,
        authentication_type="jwt",
        openapi_tags=("Conversations",),
        summary="A new conversation of yours from a file /export made",
        expose_in=(ExposeIn.REST, ExposeIn.SDK),
    )
    def import_route(self, body: ConversationFile) -> ConversationModel:
        loaded: ConversationModel = load(self, body)
        return loaded

    @custom_route(
        method="GET",
        path="/{conversation_id}/events",
        authentication_type="jwt",
        expose_in=(ExposeIn.REST,),
        response_class=StreamingResponse,
        openapi_tags=("Conversations",),
        summary="Follow a conversation live: each change as a server-sent event, naming what changed (read it over REST)",
    )
    async def events_route(
        self, request: Request, conversation_id: str
    ) -> StreamingResponse:
        # Only someone who can read the conversation follows it: anyone else
        # gets the same 404 as for a conversation that doesn't exist.
        await call_off_loop(self.get, id=conversation_id)
        user_id = str(self.requester.id)
        queue = FEED.join(conversation_id, user_id)
        return event_stream(
            _follow(
                request,
                conversation_id,
                queue,
                partial(
                    still_signed_in,
                    request,
                    self.model_registry,
                    user_id,
                    partial(_may_read, self.model_registry, user_id, conversation_id),
                ),
            )
        )


class ConversationUserManager(AbstractBLLManager, RouterMixin):
    _model = ConversationUserModel

    prefix: ClassVar[Optional[str]] = "/v1/conversation/user"
    tags: ClassVar[Optional[List[str]]] = ["Conversation Users"]
    auth_type: ClassVar[AuthType] = AuthType.JWT

    def create_validation(self, entity: Any) -> None:
        # The requester must see the conversation; editing it is the
        # permission check on create.
        ConversationManager(
            requester_id=self.requester.id, model_registry=self.model_registry
        ).get(id=entity.conversation_id)

    def create(self, **kwargs: Any) -> Any:
        """Memberships with their grants: the same as adding participants.
        Every user named, singly or in a batch, must be one the requester
        can see, checked before any membership is written."""
        entities = kwargs.get("entities")
        named = entities if isinstance(entities, list) else [kwargs]
        for fields in named:
            # Any id named is checked, an empty one included: it is no user,
            # and must be a 404 rather than reach the foreign key.
            user_id = dict(fields).get("user_id")
            if user_id is not None:
                require_visible_user(
                    self.model_registry, self.requester.id, str(user_id)
                )
        result = super().create(**kwargs)
        conversations = ConversationManager.as_root(self.model_registry)
        for membership in created_records(result):
            owner = conversations.get(id=membership.conversation_id).user_id
            if owner != membership.user_id:
                _grant(
                    self.model_registry, membership.conversation_id, membership.user_id
                )
        return result

    def update(self, id: str, **kwargs: Any) -> Any:
        """Only the participant changes their own membership: what it holds
        (a favourite) is theirs, not the conversation's."""
        membership = self.get(id=id)
        if (
            not server_side(self.requester.id)
            and membership.user_id != self.requester.id
        ):
            raise HTTPException(
                status_code=403, detail="Only the participant changes their membership"
            )
        return super().update(id, **kwargs)

    def delete(self, id: str) -> None:
        """Deleting a membership removes the participant, under the same
        rules (the owner removes anyone; a participant leaves)."""
        membership = self.get(id=id)
        ConversationManager(
            requester_id=self.requester.id, model_registry=self.model_registry
        ).remove_participant(membership.conversation_id, membership.user_id)

    def delete_row(self, id: str) -> None:
        """Delete the membership row itself, once removal is authorized."""
        super().delete(id)


class ConversationBranchManager(AbstractBLLManager, RouterMixin):
    """A conversation's branches: made by whoever may post in it, which puts
    the conversation on the new one. None is changed or deleted: what they
    show goes on being the conversation's."""

    _model = ConversationBranchModel

    prefix: ClassVar[Optional[str]] = "/v1/conversation/branch"
    tags: ClassVar[Optional[List[str]]] = ["Conversation Branches"]
    auth_type: ClassVar[AuthType] = AuthType.JWT
    routes_to_register: ClassVar[Optional[List[RouteType]]] = [
        RouteType.GET,
        RouteType.LIST,
        RouteType.CREATE,
    ]

    @property
    def _conversations(self) -> ConversationManager:
        return ConversationManager(
            requester_id=self.requester.id, model_registry=self.model_registry
        )

    def create_validation(self, entity: Any) -> None:
        self._conversations.get(id=entity.conversation_id)
        if self.count(conversation_id=entity.conversation_id) >= MAX_BRANCHES:
            raise HTTPException(
                status_code=409,
                detail=f"A conversation has at most {MAX_BRANCHES} branches",
            )

    def create(self, **kwargs: Any) -> Any:
        """A branch after a message of the conversation (or from its start),
        which the conversation is then on."""

        def leaving(fields: Dict[str, Any]) -> Dict[str, Any]:
            fields["parent_id"] = fields["after_created_at"] = None
            after = fields.get("after_message_id")
            # Anything malformed is left for validation (422).
            if isinstance(after, str):
                message = self._conversations.messages.get(id=after)
                if message.conversation_id != fields.get("conversation_id"):
                    raise field_error(
                        ("body", "after_message_id"),
                        "This message is in another conversation",
                    )
                fields["parent_id"] = message.branch_id
                fields["after_created_at"] = message.created_at
            return fields

        with self.trusted_fields("parent_id", "after_created_at"):
            result = super().create(**each_created(kwargs, leaving))
        for branch in created_records(result):
            self._conversations.switch_branch(branch.conversation_id, branch.id)
        return result

    def delete(self, id: str) -> None:
        """Never: the branches that leave it show its messages."""
        raise HTTPException(status_code=405, detail=BRANCHES_STAY)

    def require(self, conversation_id: str, branch_id: str) -> None:
        """404 unless it is a branch of the conversation."""
        if not self.list(id=branch_id, conversation_id=conversation_id, limit=1):
            raise HTTPException(status_code=404, detail="Branch not found")


class MessageModel(
    ApplicationModel,
    UpdateMixinModel,
    ParentMixinModel.Optional,
    ConversationModel.Reference,
    metaclass=ModelMeta,
):
    content: str = Field(..., description="Content of the message")
    edited_at: Optional[datetime] = Field(
        None, description="When message was last edited"
    )
    is_deleted: bool = Field(False, description="Whether message is soft deleted")
    user_id: Optional[str] = Field(
        None, description="The user who wrote the message; none for an agent"
    )
    # Set only by loading a conversation from a file (ConversationFile).
    imported_author: Optional[str] = Field(
        None,
        description="Who wrote the message, according to the file it was loaded from",
    )
    written_at: Optional[datetime] = Field(
        None,
        description="When it was written, according to the file it was loaded from",
    )
    branch_id: Optional[str] = Field(
        None, description="The branch the message is in; none: the first line"
    )

    table_comment: ClassVar[str] = (
        "Messages represent individual communications within conversations, "
        "supporting threading via parent_id and edit history tracking."
    )
    # The list reads this table serves, matched to their filter (SF Data,
    # created_at index plan); its migration builds them CONCURRENTLY.
    table_indexes: ClassVar[tuple[TableIndex, ...]] = (
        TableIndex(
            name="ix_messages_conversation_created_live",
            columns=("conversation_id", "created_at", "id"),
            where="deleted_at IS NULL",
        ),
    )
    permission_references: ClassVar[List[str]] = ["conversation"]

    class Create(BaseModel, ConversationModel.Reference.ID, ParentMixinModel.Optional):
        content: str = Field(..., description="Content of the message")
        user_id: Optional[str] = Field(
            None, description="Set by the server: the poster, or none for an agent"
        )
        branch_id: Optional[str] = Field(
            None,
            description="The branch to post in; none: the one the conversation is on",
        )

    class Update(BaseModel):
        content: Optional[str] = Field(None, description="New content for the message")
        edited_at: Optional[datetime] = Field(None, description="Set by the server")

    class Search(
        ApplicationModel.Search,
        UpdateMixinModel.Search,
        ParentMixinModel.Search,
        ConversationModel.Reference.ID.Search,
    ):
        content: Optional[StringSearchModel] = None
        user_id: Optional[StringSearchModel] = None
        is_deleted: Optional[bool] = None
        branch_id: Optional[StringSearchModel] = None


# It names MessageModel, defined after the manager whose route answers it.
ConversationMessages.model_rebuild()


class RewriteMessage(RouteModel):
    content: str = Field(..., min_length=1, description="What it says instead")


# The longest recording a voice message takes: what the ai extension
# transcribes (its MAX_AUDIO_BYTES).
MAX_RECORDING_BYTES = 25 * 1024 * 1024


class VoiceMessageRequest(RouteModel):
    conversation_id: str = Field(..., description="The conversation")
    audio_base64: Annotated[
        str, FileField(max_bytes=MAX_RECORDING_BYTES, name_field="filename")
    ] = Field(
        ...,
        description="The recording: base64 in JSON, the file itself in "
        "multipart/form-data",
    )
    filename: str = Field("audio.webm", description="The recording's file name")
    parent_id: Optional[str] = Field(None, description="The message replied to")


class ThreadResponse(RouteModel):
    messages: List[MessageModel]


class MessageManager(AbstractBLLManager, RouterMixin):
    _model = MessageModel

    prefix: ClassVar[Optional[str]] = "/v1/message"
    tags: ClassVar[Optional[List[str]]] = ["Messages"]
    auth_type: ClassVar[AuthType] = AuthType.JWT

    @property
    def feedbacks(self) -> "FeedbackManager":
        return FeedbackManager(
            requester_id=self.requester.id, model_registry=self.model_registry
        )

    def create_validation(self, entity: Any) -> None:
        conversation = ConversationManager(
            requester_id=self.requester.id, model_registry=self.model_registry
        ).get(id=entity.conversation_id)
        if entity.parent_id:
            parent = self.get(id=entity.parent_id)
            if parent.conversation_id != conversation.id:
                raise field_error(
                    ("body", "parent_id"), "A reply is in its parent's conversation"
                )
        if entity.branch_id and entity.branch_id != conversation.branch_id:
            self._branches.require(conversation.id, entity.branch_id)

    @property
    def _branches(self) -> ConversationBranchManager:
        return ConversationBranchManager(
            requester_id=self.requester.id, model_registry=self.model_registry
        )

    def _current_branch(self, conversation_id: Any) -> Optional[str]:
        """The branch the conversation is on; None too for what names no
        conversation, which validation answers."""
        if not isinstance(conversation_id, str):
            return None
        conversation = ConversationManager(
            requester_id=self.requester.id, model_registry=self.model_registry
        ).get(id=conversation_id)
        branch_id: Optional[str] = conversation.branch_id
        return branch_id

    def create(self, **kwargs: Any) -> Any:
        """Messages by the requester (ROOT and SYSTEM name the author, or
        none), in the branch named or the one the conversation is on. Agent
        replies to new messages are the ``ai_agents`` extension's create
        hook."""
        authored = owned_by(self.requester.id, server_may_leave_unowned=True)

        def placed(fields: Dict[str, Any]) -> Dict[str, Any]:
            fields = authored(fields)
            if not fields.get("branch_id"):
                fields["branch_id"] = self._current_branch(
                    fields.get("conversation_id")
                )
            return fields

        result = super().create(**each_created(kwargs, placed))
        for message in created_records(result):
            announce(message.conversation_id, MESSAGE_CREATED, message.id)
        return result

    def create_agent_message(self, **kwargs: Any) -> Any:
        """A message an agent posts, with no author, into a conversation
        the requester (the agent's user) can post in. ``branch_id=None`` is
        the first line; left out, the branch the conversation is on."""
        kwargs.pop("entities", None)
        kwargs["user_id"] = None
        if "branch_id" not in kwargs:
            kwargs["branch_id"] = self._current_branch(kwargs.get("conversation_id"))
        result = super().create(**kwargs)
        for message in created_records(result):
            announce(message.conversation_id, MESSAGE_CREATED, message.id)
        return result

    def update(self, id: str, **kwargs: Any) -> Any:
        """Only the author edits a message; an edit is stamped."""
        message = self.get(id=id)
        if not server_side(self.requester.id) and message.user_id != self.requester.id:
            raise HTTPException(
                status_code=403, detail="Only the author edits a message"
            )
        kwargs.pop("edited_at", None)
        if "content" in kwargs:
            kwargs["edited_at"] = datetime.now(timezone.utc)
        result = super().update(id, **kwargs)
        announce(message.conversation_id, MESSAGE_UPDATED, id)
        return result

    def _author_may_delete(self, message: MessageModel) -> bool:
        """Whether the message's author, the requester, can still post in its
        conversation and no explicit no there keeps them from deleting."""
        from zephyrex.database.StaticPermissions import PermissionType, record_denied

        author = str(self.requester.id)
        if not can_edit(
            self.model_registry, author, "conversation", message.conversation_id
        ):
            return False
        manager = self.model_registry.DB.manager
        with manager._get_db_session() as session:
            return not record_denied(
                author,
                self.DB,
                str(message.id),
                session,
                manager.Base,
                PermissionType.DELETE,
            )

    def delete(self, id: str) -> None:
        """The author or the conversation's owner deletes a message."""
        message = self.get(id=id)
        if server_side(self.requester.id):
            super().delete(id)
            announce(message.conversation_id, MESSAGE_DELETED, id)
            return
        if message.user_id == self.requester.id:
            if not self._author_may_delete(message):
                raise HTTPException(
                    status_code=403, detail="Only who can post here deletes a message"
                )
            # Taking part grants no DELETE on the conversation, which the
            # database would ask for: the author's right is checked above.
            self.DB.delete(
                requester_id=self.requester.id,
                model_registry=self.model_registry,
                check_permissions=False,
                id=id,
            )
            announce(message.conversation_id, MESSAGE_DELETED, id)
            return
        conversation = ConversationManager(
            requester_id=self.requester.id, model_registry=self.model_registry
        ).get(id=message.conversation_id)
        if conversation.user_id != self.requester.id:
            raise HTTPException(
                status_code=403,
                detail="Only the author or the conversation's owner deletes a message",
            )
        # The database lets only a row's creator delete it; the owner's
        # moderation is authorized here, so the row goes as ROOT.
        MessageManager.as_root(self.model_registry).delete(id)

    def get_thread(
        self, message_id: str, depth: int = MAX_THREAD_DEPTH
    ) -> List[MessageModel]:
        """A message and its replies, ``depth`` levels down (at most
        ``MAX_THREAD_DEPTH``), oldest first at each level."""
        depth = max(0, min(depth, MAX_THREAD_DEPTH))
        thread = [self.get(id=message_id)]
        level = [message_id]
        for _ in range(depth):
            # One read per level; replies stay grouped under their parents in
            # the level's order, oldest first under each.
            found = self.list(
                filters=[self.DB.parent_id.in_(level)],
                sort_by="created_at",
                sort_order="asc",
            )
            position = {str(parent): index for index, parent in enumerate(level)}
            replies: List[MessageModel] = sorted(
                found, key=lambda reply: position[str(reply.parent_id)]
            )
            if not replies:
                break
            thread.extend(replies)
            if len(thread) >= MAX_THREAD_MESSAGES:
                return thread[:MAX_THREAD_MESSAGES]
            level = [reply.id for reply in replies]
        return thread

    def shown(self, conversation_id: str, branch_id: Optional[str]) -> Any:
        """The filter for the messages a branch shows (None: the first
        line); 404 for a branch the conversation doesn't have."""
        branches: Dict[str, Any] = {}
        if branch_id is not None:
            found = self._branches.list(conversation_id=conversation_id)
            branches = {str(branch.id): branch for branch in found}
            if branch_id not in branches:
                raise HTTPException(status_code=404, detail="Branch not found")
        return shown_in(self.DB, branches, branch_id)

    def recent(
        self,
        conversation_id: str,
        limit: int,
        branch_id: Optional[str] = CURRENT,
        before: Optional[str] = None,
        **where: Any,
    ) -> List[MessageModel]:
        """The last ``limit`` messages of a branch (the one the conversation
        is on, unless named; None: the first line), oldest first; with
        ``before``, of those before that message."""
        if branch_id is CURRENT:
            branch_id = self._current_branch(conversation_id)
        filters = [self.shown(conversation_id, branch_id)]
        if before is not None:
            limiting = self.get(id=before)
            filters.append(
                up_to(self.DB, limiting.created_at, limiting.id, itself=False)
            )
        newest = self.list(
            conversation_id=conversation_id,
            filters=filters + list(where.pop("filters", [])),
            sort_by="created_at",
            sort_order="desc",
            limit=limit,
            **where,
        )
        return list(reversed(newest))

    def rewrite(self, message_id: str, content: str) -> MessageModel:
        """The requester's message said another way, in a new branch that
        leaves before it: the old one and what followed stay."""
        message = self.get(id=message_id)
        if message.user_id != self.requester.id:
            raise HTTPException(
                status_code=403, detail="Only the author rewrites a message"
            )
        previous = self.recent(
            message.conversation_id, 1, message.branch_id, before=message_id
        )
        branch = self._branches.create(
            conversation_id=message.conversation_id,
            after_message_id=previous[0].id if previous else None,
        )
        rewritten: MessageModel = self.create(
            conversation_id=message.conversation_id,
            content=content,
            parent_id=message.parent_id,
            branch_id=branch.id,
        )
        return rewritten

    @custom_route(
        method="POST",
        path="/{message_id}/rewrite",
        input_model=RewriteMessage,
        output_model=MessageModel,
        status_code=201,
        authentication_type="jwt",
        openapi_tags=("Messages",),
        summary="Say a message of yours another way and go on from there, in a new branch",
        expose_in=(ExposeIn.REST, ExposeIn.SDK),
    )
    def rewrite_route(self, message_id: str, body: RewriteMessage) -> MessageModel:
        return self.rewrite(message_id, body.content)

    @custom_route(
        method="GET",
        path="/{message_id}/thread",
        output_model=ThreadResponse,
        authentication_type="jwt",
        openapi_tags=("Messages",),
        summary="A message and its replies",
        expose_in=(ExposeIn.REST, ExposeIn.SDK),
    )
    def thread_route(
        self, message_id: str, depth: int = MAX_THREAD_DEPTH
    ) -> ThreadResponse:
        return ThreadResponse(messages=self.get_thread(message_id, depth))

    @custom_route(
        method="POST",
        path="/voice",
        input_model=VoiceMessageRequest,
        output_model=MessageModel,
        authentication_type="jwt",
        openapi_tags=("Messages",),
        summary="Post a recording as a message, transcribed by the AI extension",
        expose_in=(ExposeIn.REST, ExposeIn.SDK),
    )
    async def voice_route(self, body: VoiceMessageRequest) -> MessageModel:
        # The caller must be able to post before any audio leaves the server.
        conversations = await call_off_loop(
            ConversationManager,
            requester_id=self.requester.id,
            model_registry=self.model_registry,
        )
        await call_off_loop(conversations.get, id=body.conversation_id)
        text = await _transcribe(body.audio_base64, body.filename, self.requester.id)
        message: MessageModel = await call_off_loop(
            self.create,
            conversation_id=body.conversation_id,
            content=text,
            parent_id=body.parent_id,
        )
        return message


class FeedbackModel(
    ApplicationModel,
    UpdateMixinModel,
    UserModel.Reference.ID.Optional,
    MessageModel.Reference,
    metaclass=ModelMeta,
):
    content: str = Field(..., description="Feedback content")
    positive: Optional[bool] = Field(
        None,
        description="Whether this is positive (True), negative (False), or neutral (None) feedback",
    )

    table_comment: ClassVar[str] = (
        "Feedback on messages from users, supporting positive/negative/neutral sentiment "
        "for message quality assessment and AI training."
    )
    permission_references: ClassVar[List[str]] = ["message"]

    class Create(BaseModel, MessageModel.Reference.ID, UserModel.Reference.ID.Optional):
        content: str = Field(..., description="Feedback content")
        positive: Optional[bool] = Field(
            None, description="Whether this is positive feedback"
        )

    class Update(BaseModel):
        content: Optional[str] = Field(None, description="Feedback content")
        positive: Optional[bool] = Field(
            None, description="Whether this is positive feedback"
        )

    class Search(
        ApplicationModel.Search,
        UpdateMixinModel.Search,
        UserModel.Reference.ID.Search,
        MessageModel.Reference.ID.Search,
    ):
        content: Optional[StringSearchModel] = None
        positive: Optional[bool] = None


class FeedbackManager(AbstractBLLManager, RouterMixin):
    _model = FeedbackModel

    prefix: ClassVar[Optional[str]] = "/v1/feedback"
    tags: ClassVar[Optional[List[str]]] = ["Feedback"]
    auth_type: ClassVar[AuthType] = AuthType.JWT

    def create_validation(self, entity: Any) -> None:
        MessageManager(
            requester_id=self.requester.id, model_registry=self.model_registry
        ).get(id=entity.message_id)

    def create(self, **kwargs: Any) -> Any:
        return super().create(**each_created(kwargs, owned_by(self.requester.id)))

    def _own(self, id: str) -> None:
        if (
            not server_side(self.requester.id)
            and self.get(id=id).user_id != self.requester.id
        ):
            raise HTTPException(status_code=403, detail="Feedback is its author's")

    def update(self, id: str, **kwargs: Any) -> Any:
        self._own(id)
        return super().update(id, **kwargs)

    def delete(self, id: str) -> None:
        self._own(id)
        super().delete(id)


class ArtifactModel(
    ApplicationModel,
    UpdateMixinModel,
    ParentMixinModel.Optional,
    NameMixinModel.Optional,
    UserModel.Reference.Optional,
    ConversationModel.Reference.Optional,
    MessageModel.Reference.Optional,
    metaclass=ModelMeta,
):
    relative_path: str = Field(..., description="Relative path to the artifact")
    hosted_path: str = Field(..., description="Hosted path to the artifact")
    content: Optional[str] = Field(None, description="Embedded content of the artifact")
    encrypted: bool = Field(False, description="Whether the artifact is encrypted")
    file_size: Optional[int] = Field(None, description="File size in bytes")
    mime_type: Optional[str] = Field(None, description="MIME type of the file")

    table_comment: ClassVar[str] = (
        "Artifacts represent files and content attachments associated with conversations "
        "and messages, supporting encryption and various content types."
    )
    permission_references: ClassVar[List[str]] = ["conversation"]

    class Create(
        BaseModel,
        NameMixinModel,
        ParentMixinModel.Optional,
        UserModel.Reference.ID.Optional,
    ):
        relative_path: str = Field(..., description="Relative path to the artifact")
        hosted_path: str = Field(..., description="Hosted path to the artifact")
        content: Optional[str] = Field(
            None, description="Embedded content of the artifact"
        )
        conversation_id: Optional[str] = Field(
            None, description="ID of the conversation this artifact belongs to"
        )
        message_id: Optional[str] = Field(None, description="ID of the source message")
        encrypted: bool = Field(False, description="Whether the artifact is encrypted")
        file_size: Optional[int] = Field(None, description="File size in bytes")
        mime_type: Optional[str] = Field(None, description="MIME type of the file")

        @model_validator(mode="after")
        def validate_artifact_create(self) -> "ArtifactModel.Create":
            if not self.conversation_id and not self.message_id:
                raise ValueError(
                    "Either conversation_id or message_id must be provided"
                )
            return self

    class Update(BaseModel, NameMixinModel.Optional, ParentMixinModel.Optional):
        relative_path: Optional[str] = Field(
            None, description="Relative path to the artifact"
        )
        hosted_path: Optional[str] = Field(
            None, description="Hosted path to the artifact"
        )
        content: Optional[str] = Field(
            None, description="Embedded content of the artifact"
        )
        encrypted: Optional[bool] = Field(
            None, description="Whether the artifact is encrypted"
        )
        file_size: Optional[int] = Field(None, description="File size in bytes")
        mime_type: Optional[str] = Field(None, description="MIME type of the file")

    class Search(
        ApplicationModel.Search,
        UpdateMixinModel.Search,
        NameMixinModel.Search,
        ParentMixinModel.Search,
        UserModel.Reference.ID.Search,
        ConversationModel.Reference.ID.Search,
        MessageModel.Reference.ID.Search,
    ):
        relative_path: Optional[StringSearchModel] = None
        hosted_path: Optional[StringSearchModel] = None
        file_size: Optional[int] = None
        mime_type: Optional[StringSearchModel] = None
        encrypted: Optional[bool] = None


class ArtifactManager(AbstractBLLManager, RouterMixin):
    _model = ArtifactModel

    prefix: ClassVar[Optional[str]] = "/v1/artifact"
    tags: ClassVar[Optional[List[str]]] = ["Artifacts"]
    auth_type: ClassVar[AuthType] = AuthType.JWT

    def create_validation(self, entity: Any) -> None:
        ConversationManager(
            requester_id=self.requester.id, model_registry=self.model_registry
        ).get(id=entity.conversation_id)

    def create(self, **kwargs: Any) -> Any:
        """Artifacts by the requester, each in its message's conversation."""
        authored = owned_by(self.requester.id)
        messages = MessageManager(
            requester_id=self.requester.id, model_registry=self.model_registry
        )

        def placed(fields: Dict[str, Any]) -> Dict[str, Any]:
            fields = authored(fields)
            if fields.get("message_id"):
                message = messages.get(id=fields["message_id"])
                if fields.get("conversation_id") not in (None, message.conversation_id):
                    raise field_error(
                        ("body", "message_id"),
                        "An artifact is in its message's conversation",
                    )
                fields["conversation_id"] = message.conversation_id
            return fields

        from zephyrex.extensions.conversations.BLL_ArtifactVersions import (
            keep_version,
        )

        # A file and its first version are written together.
        with self.model_registry.DB.manager.unit_of_work():
            result = super().create(**each_created(kwargs, placed))
            for artifact in created_records(result):
                if artifact.content is not None:
                    keep_version(self.model_registry, artifact, str(self.requester.id))
        return result

    def update(self, id: str, **kwargs: Any) -> Any:
        """A change of its content is a new version (see
        ``BLL_ArtifactVersions``)."""
        if "content" not in kwargs:
            return super().update(id, **kwargs)
        from zephyrex.extensions.conversations.BLL_ArtifactVersions import (
            keep_version,
        )

        with self.model_registry.DB.manager.unit_of_work():
            before = self.get(id=id)
            result = super().update(id, **kwargs)
            if result.content != before.content:
                keep_version(
                    self.model_registry, result, str(self.requester.id), before
                )
        return result

    def files(self, conversation_id: str) -> ConversationFiles:
        """The conversation's files in their folders, for whoever may read
        it: names and sizes, no content."""
        ConversationManager(
            requester_id=self.requester.id, model_registry=self.model_registry
        ).get(id=conversation_id)
        table = self.DB
        with self.model_registry.DB.manager._get_db_session() as session:
            rows = (
                session.query(
                    table.id, table.relative_path, table.mime_type, table.file_size
                )
                .filter(
                    table.conversation_id == conversation_id,
                    table.deleted_at.is_(None),
                )
                .order_by(table.created_at.desc(), table.id)
                .limit(MAX_FILES + 1)
                .all()
            )
        return ConversationFiles(
            entries=tree(
                StoredFile(
                    id=str(row.id),
                    relative_path=row.relative_path,
                    mime_type=row.mime_type,
                    file_size=row.file_size,
                )
                for row in rows[:MAX_FILES]
            ),
            more=len(rows) > MAX_FILES,
        )


def _grant(model_registry: Any, conversation_id: str, user_id: str) -> None:
    """Give a participant view and edit on the conversation."""
    from zephyrex.extensions.acl_rbac.BLL_ACL import PermissionManager

    PermissionManager.as_root(model_registry).create(
        resource_type="conversations",
        resource_id=conversation_id,
        user_id=user_id,
        can_view=True,
        can_edit=True,
    )


def _revoke(model_registry: Any, conversation_id: str, user_id: str) -> None:
    from zephyrex.extensions.acl_rbac.BLL_ACL import PermissionManager

    permissions = PermissionManager.as_root(model_registry)
    for grant in permissions.list(
        resource_type="conversations", resource_id=conversation_id, user_id=user_id
    ):
        permissions.delete(id=grant.id)


async def _transcribe(audio_base64: str, filename: str, requester_id: str) -> str:
    """The text of a recording, through the AI extension's transcription made
    for ``requester_id`` (503 when no transcribing model is configured)."""
    from zephyrex.extensions.ai.EXT_AI import EXT_AI

    transcript: Dict[str, Any] = await EXT_AI.transcribe(
        audio_base64, filename, requester_id=requester_id
    )
    text = str(transcript.get("text", "")).strip()
    if not text:
        raise HTTPException(status_code=422, detail="No speech was heard")
    return text


DirectMessageResponse.model_rebuild()

# A conversation is a room (``rooms`` extension): its participants hear its
# own changes and its messages' as they happen. A whisper's messages are in
# the whisper's own conversation, so only its participants hear them.
room_of(ConversationManager, lambda conversation: ("conversation", conversation.id))
room_of(MessageManager, lambda message: ("conversation", message.conversation_id))
