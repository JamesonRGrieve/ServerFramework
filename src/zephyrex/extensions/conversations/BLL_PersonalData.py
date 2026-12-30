# SPDX-License-Identifier: AGPL-3.0-or-later
"""What conversations hold about a user, for the export of their data
(``privacy.Export``).

It is what they wrote, uploaded or decided, wherever it is, and the
conversations they own, with what no account wrote there (an agent's answers,
messages loaded from a file). What other people wrote is theirs, and is not
in it."""

from typing import Any, Dict, List

from sqlalchemy import select

from zephyrex.extensions.conversations.BLL_AnswerChoices import AnswerChoiceModel
from zephyrex.extensions.conversations.BLL_ArtifactComments import (
    ArtifactCommentModel,
)
from zephyrex.extensions.conversations.BLL_ArtifactVersions import (
    ArtifactVersionModel,
)
from zephyrex.extensions.conversations.BLL_Conversations import (
    ArtifactModel,
    ConversationModel,
    ConversationUserModel,
    FeedbackModel,
    MessageModel,
)
from zephyrex.extensions.conversations.BLL_ConversationShares import (
    ConversationShareModel,
)
from zephyrex.extensions.privacy.Export import register_exporter
from zephyrex.logic.RootAccess import db_for, live_rows

_THEIRS = (
    ("conversations", ConversationModel),
    ("memberships", ConversationUserModel),
    ("feedback", FeedbackModel),
    ("answer_choices", AnswerChoiceModel),
    ("files", ArtifactModel),
    ("file_versions", ArtifactVersionModel),
    ("file_comments", ArtifactCommentModel),
    ("shares", ConversationShareModel),
)


def export_conversations(user_id: str, model_registry: Any) -> Dict[str, Any]:
    """The user's conversations, messages and files, by kind."""
    owned = db_for(ConversationModel, model_registry)

    def written(db: Any) -> List[Any]:
        in_theirs = db.conversation_id.in_(
            select(owned.id).where(owned.user_id == user_id, owned.deleted_at.is_(None))
        )
        return [(db.user_id == user_id) | (db.user_id.is_(None) & in_theirs)]

    sections: Dict[str, Any] = {
        name: live_rows(model, model_registry, where=lambda db: [db.user_id == user_id])
        for name, model in _THEIRS
    }
    sections["messages"] = live_rows(MessageModel, model_registry, where=written)
    return sections


register_exporter("conversations", export_conversations)
