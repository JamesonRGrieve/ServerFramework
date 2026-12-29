# SPDX-License-Identifier: AGPL-3.0-or-later
"""Which of two answers to a message was better.

Two answers to one message are two ways the conversation goes on after it:
the message's own branch and one that leaves there, or two that do (see
``Branches``). Choosing puts the conversation on the better one, for everyone
in it, and keeps who chose what. The other answer stays, and choosing again
is another record: the latest says what stands."""

from typing import Any, ClassVar, Dict, List, Optional

from pydantic import Field

from zephyrex.extensions.conversations.BLL_Conversations import (
    ConversationManager,
    ConversationModel,
)
from zephyrex.lib.ValidationErrors import field_error
from zephyrex.logic.AbstractLogicManager import (
    AbstractBLLManager,
    ApplicationModel,
    ModelMeta,
    StringSearchModel,
    UpdateMixinModel,
)
from zephyrex.logic.AbstractLogicManager.ownership import (
    created_records,
    each_created,
    owned_by,
)
from zephyrex.logic.BLL_Auth import UserModel
from zephyrex.pydantic2.fastapi import AuthType, RouterMixin
from zephyrex.pydantic2.fastapi.types import RouteType
from zephyrex.pydantic2.registry import BaseModel


class AnswerChoiceModel(
    ApplicationModel,
    UpdateMixinModel,
    ConversationModel.Reference,
    UserModel.Reference.Optional,
    metaclass=ModelMeta,
):
    message_id: str = Field(..., description="The message both answers are to")
    branch_id: Optional[str] = Field(
        None, description="The branch of the better answer; none: the first line"
    )
    other_branch_id: Optional[str] = Field(
        None, description="The branch of the other answer; none: the first line"
    )

    table_comment: ClassVar[str] = "Which of two answers to a message was better"
    permission_references: ClassVar[List[str]] = ["conversation"]

    class Create(
        BaseModel, ConversationModel.Reference.ID, UserModel.Reference.ID.Optional
    ):
        message_id: str = Field(..., description="The message both answers are to")
        branch_id: Optional[str] = Field(
            ..., description="The branch of the better answer; null: the first line"
        )
        other_branch_id: Optional[str] = Field(
            ..., description="The branch of the other answer; null: the first line"
        )

    class Update(BaseModel):
        pass

    class Search(
        ApplicationModel.Search,
        UpdateMixinModel.Search,
        ConversationModel.Reference.ID.Search,
        UserModel.Reference.ID.Search,
    ):
        message_id: Optional[StringSearchModel] = None
        branch_id: Optional[StringSearchModel] = None


class AnswerChoiceManager(AbstractBLLManager, RouterMixin):
    """Made by whoever may post in the conversation, for themselves."""

    _model = AnswerChoiceModel

    prefix: ClassVar[Optional[str]] = "/v1/answer-choice"
    tags: ClassVar[Optional[List[str]]] = ["Answer Choices"]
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
        conversations = self._conversations
        message = conversations.messages.get(id=entity.message_id)
        if message.conversation_id != entity.conversation_id:
            raise field_error(
                ("body", "message_id"), "This message is in another conversation"
            )
        if entity.branch_id == entity.other_branch_id:
            raise field_error(
                ("body", "other_branch_id"), "Two answers are in two branches"
            )
        named: Dict[str, Optional[str]] = {
            "branch_id": entity.branch_id,
            "other_branch_id": entity.other_branch_id,
        }
        leaving = {
            branch.id
            for branch in conversations.branches.list(
                conversation_id=entity.conversation_id, after_message_id=message.id
            )
        }
        for name, branch_id in named.items():
            if branch_id != message.branch_id and branch_id not in leaving:
                raise field_error(
                    ("body", name), "This branch doesn't go on from the message"
                )

    def create(self, **kwargs: Any) -> Any:
        result = super().create(**each_created(kwargs, owned_by(self.requester.id)))
        for choice in created_records(result):
            self._conversations.switch_branch(choice.conversation_id, choice.branch_id)
        return result
