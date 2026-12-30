# SPDX-License-Identifier: AGPL-3.0-or-later
"""A conversation as a file: saved from one app, loaded into the same or
another (AGInteractive #38).

The file is :class:`ConversationFile` as JSON. ``format`` and ``version`` say
what it is; a change an older reader would get wrong raises ``version``. It
names people by the name the person saving it sees, never by id or address.
Authors and messages carry a ``ref`` of the file's own. Not in it: deleted
messages, participants who wrote nothing, feedback, artifacts, and the
branches the conversation isn't on.

A file is only what someone says a conversation was. So nothing loaded is
credited to an account of this server: every loaded message has
``imported_author`` (the name in the file) and ``written_at`` (its time in the
file), which nothing but a load sets, and ``created_at`` is when it was
loaded. A person's message belongs to whoever loaded it (``user_id``), and an
agent's has no author, as any agent's. Loading wakes no agent and expands no
prompt: the messages were answered where they were written."""

import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Literal, Optional

from fastapi import HTTPException
from pydantic import BaseModel as RouteModel
from pydantic import Field, model_validator
from sqlalchemy import insert

from zephyrex.extensions.conversations.Branches import CURRENT
from zephyrex.lib.DateTimeUtils import ensure_utc, utc_now
from zephyrex.logic.BLL_Auth import UserModel

FORMAT = "zephyrex.conversation"
MAX_FILE_MESSAGES = 10000
MAX_NAME = 200
UNKNOWN_PERSON = "Unknown person"
AGENT = "Agent"
UNNAMED = "Imported conversation"


class FileConversation(RouteModel):
    name: Optional[str] = Field(None, max_length=MAX_NAME)
    description: Optional[str] = None
    is_group_chat: bool = False
    created_at: Optional[datetime] = None


class FileAuthor(RouteModel):
    ref: str = Field(..., min_length=1, max_length=64)
    kind: Literal["user", "agent"]
    name: str = Field(..., min_length=1, max_length=MAX_NAME)
    imported: bool = Field(
        False,
        description="The name is only what a loaded file said: no account here "
        "wrote these messages. Not read when a file is loaded, where every "
        "author is so",
    )


class FileMessage(RouteModel):
    ref: str = Field(..., min_length=1, max_length=64)
    author: str = Field(..., description="The ref of one of ``authors``")
    parent: Optional[str] = Field(
        None, description="The ref of the message replied to, earlier in the file"
    )
    content: str
    written_at: Optional[datetime] = None
    edited_at: Optional[datetime] = None
    withheld: bool = Field(
        False,
        description="The text is left out: it was edited after it was shared",
    )


class ConversationFile(RouteModel):
    format: Literal["zephyrex.conversation"]
    version: Literal[1]
    exported_at: Optional[datetime] = None
    conversation: FileConversation
    authors: List[FileAuthor] = Field(..., max_length=MAX_FILE_MESSAGES)
    messages: List[FileMessage] = Field(
        ..., max_length=MAX_FILE_MESSAGES, description="Oldest first"
    )

    @model_validator(mode="after")
    def _refs_name_something(self) -> "ConversationFile":
        authors = {author.ref for author in self.authors}
        if len(authors) != len(self.authors):
            raise ValueError("two authors have the same ref")
        earlier: set[str] = set()
        for message in self.messages:
            if message.ref in earlier:
                raise ValueError(f"two messages have the ref {message.ref!r}")
            if message.author not in authors:
                raise ValueError(f"message {message.ref!r} names no author listed")
            if message.parent is not None and message.parent not in earlier:
                raise ValueError(
                    f"message {message.ref!r} replies to none earlier in the file"
                )
            earlier.add(message.ref)
        return self


def save(
    manager: Any,
    conversation_id: str,
    until: Optional[datetime] = None,
    branch_id: Optional[str] = CURRENT,
) -> ConversationFile:
    """The conversation as a file, for anyone who can read it: the branch it
    is on, or the one named (None: the first line). With
    ``until``, as strangers may read it: only the messages posted by then,
    without the text of one edited since (what it said then is not kept),
    and no usernames, which are half of a sign-in."""
    conversation = manager.get(id=conversation_id)
    if branch_id is CURRENT:
        branch_id = conversation.branch_id
    filters = [manager.messages.shown(conversation_id, branch_id)]
    if until is not None:
        filters.append(manager.messages.DB.created_at <= until)
    found = manager.messages.list(
        conversation_id=conversation_id,
        is_deleted=False,
        filters=filters,
        sort_by="created_at",
        sort_order="asc",
        limit=MAX_FILE_MESSAGES + 1,
    )
    if len(found) > MAX_FILE_MESSAGES:
        # Never a file that silently leaves some out.
        raise HTTPException(
            status_code=409,
            detail=f"Only conversations of up to {MAX_FILE_MESSAGES} messages "
            "can be saved as a file",
        )
    names = _names(
        manager,
        {m.user_id for m in found if m.user_id and not m.imported_author},
        usernames=until is None,
    )
    authors: Dict[Any, FileAuthor] = {}
    refs: Dict[str, str] = {}
    messages = []
    for number, message in enumerate(found, start=1):
        kind: Literal["user", "agent"] = "user" if message.user_id else "agent"
        name = message.imported_author or names.get(str(message.user_id), AGENT)
        # Two people of one name stay two; a loaded name is all there is.
        loaded = message.imported_author is not None
        key = (kind, name, loaded, None if loaded else message.user_id)
        author = authors.setdefault(
            key,
            FileAuthor(
                ref=f"a{len(authors) + 1}",
                kind=kind,
                name=name[:MAX_NAME],
                imported=loaded,
            ),
        )
        refs[str(message.id)] = f"m{number}"
        withheld = (
            until is not None
            and message.edited_at is not None
            and ensure_utc(message.edited_at) > ensure_utc(until)
        )
        messages.append(
            FileMessage(
                ref=f"m{number}",
                author=author.ref,
                # A reply to a deleted message stands on its own.
                parent=refs.get(str(message.parent_id)),
                content="" if withheld else message.content,
                written_at=_aware(message.written_at or message.created_at),
                edited_at=_aware(message.edited_at),
                withheld=withheld,
            )
        )
    return ConversationFile(
        format=FORMAT,
        version=1,
        exported_at=utc_now(),
        conversation=FileConversation(
            name=(conversation.name or "")[:MAX_NAME] or None,
            description=conversation.description,
            is_group_chat=conversation.is_group_chat,
            created_at=_aware(conversation.created_at),
        ),
        authors=list(authors.values()),
        messages=messages,
    )


def load(manager: Any, file: ConversationFile) -> Any:
    """A new conversation of the requester's, with the file's messages: all
    of them or, on an error, nothing."""
    registry = manager.model_registry
    with registry.database_manager.unit_of_work():
        conversation = manager.create(
            name=file.conversation.name or UNNAMED,
            description=file.conversation.description,
            is_group_chat=file.conversation.is_group_chat,
        )
        rows = _rows(file, str(conversation.id), str(manager.requester.id))
        if rows:
            session = registry.DB.session()
            try:
                session.execute(insert(manager.messages.DB.__table__), rows)
                session.commit()
            finally:
                session.close()
    return conversation


def _rows(
    file: ConversationFile, conversation_id: str, requester_id: str
) -> List[Dict[str, Any]]:
    authors = {author.ref: author for author in file.authors}
    ids = {message.ref: str(uuid.uuid4()) for message in file.messages}
    # Messages are read in the order of created_at: one microsecond apart,
    # the last of them now, so what is posted next follows them.
    first = utc_now() - timedelta(microseconds=len(file.messages))
    return [
        {
            "id": ids[message.ref],
            "conversation_id": conversation_id,
            "parent_id": ids[message.parent] if message.parent else None,
            "content": message.content,
            "user_id": (
                requester_id if authors[message.author].kind == "user" else None
            ),
            "imported_author": authors[message.author].name,
            "written_at": _utc(message.written_at),
            "edited_at": _utc(message.edited_at),
            "is_deleted": False,
            "created_at": first + timedelta(microseconds=position),
            "created_by_user_id": requester_id,
        }
        for position, message in enumerate(file.messages, start=1)
    ]


def _aware(moment: Optional[datetime]) -> Optional[datetime]:
    return None if moment is None else ensure_utc(moment)


def _utc(moment: Optional[datetime]) -> Optional[datetime]:
    """In UTC: the column keeps no offset."""
    return None if moment is None else ensure_utc(moment).astimezone(timezone.utc)


def _names(manager: Any, user_ids: Iterable[str], *, usernames: bool) -> Dict[str, str]:
    """Each user's name as the requester may see it; a username stands in
    for a missing one only where ``usernames``."""
    wanted = [str(user_id) for user_id in user_ids]
    names = {user_id: UNKNOWN_PERSON for user_id in wanted}
    if not wanted:
        return names
    users = UserModel.DB(manager.model_registry.DB.manager.Base)
    for user in users.list(
        requester_id=str(manager.requester.id),
        model_registry=manager.model_registry,
        filters=[users.id.in_(wanted)],
        return_type="dto",
        override_dto=UserModel,
    ):
        full = " ".join(part for part in (user.first_name, user.last_name) if part)
        names[str(user.id)] = (
            user.display_name
            or full
            or (user.username if usernames else None)
            or UNKNOWN_PERSON
        )
    return names
