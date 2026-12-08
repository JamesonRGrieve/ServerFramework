# SPDX-License-Identifier: AGPL-3.0-or-later
"""Recovery question entity, manager, and verify helpers.

Extracted from `logic/BLL_Auth.py` (Scope #1). Apps that do not want
question-based recovery simply omit ``auth_recovery_questions`` from
APP_EXTENSIONS.
"""

import unicodedata
from datetime import datetime
from typing import Any, ClassVar, Dict, List, Optional, Type

import bcrypt
from pydantic import Field

from zephyrex.extensions.IdentityLink import register_authenticator
from zephyrex.lib.WriteOnly import refuse_write_only
from zephyrex.pydantic2.registry import BaseModel
from zephyrex.pydantic2.fastapi import AuthType, RouterMixin, RouteType
from zephyrex.logic.AbstractLogicManager import (
    AbstractBLLManager,
    ApplicationModel,
    DateSearchModel,
    ModelMeta,
    StringSearchModel,
    UpdateMixinModel,
)
from zephyrex.logic.BLL_Auth import _BCRYPT_ROUNDS, UserModel


def _normalize_answer(answer: str) -> str:
    """Normalize a recovery-question answer for hashing/comparison.

    Steps:
    1. NFKC Unicode normalization (folds compatibility variants and composes).
    2. Casefold (locale-insensitive lower-case; handles e.g. German ``ß`` → ``ss``).
    3. Collapse runs of any whitespace (incl. NBSP, ZWJ, etc.) to a single space.
    4. Strip leading/trailing whitespace.

    NFKC alone does not handle every confusable; this is best-effort to make
    a user's answer recoverable across keyboards/input methods without
    weakening security against an attacker who already has the hash.
    """
    if answer is None:
        return ""
    normalized = unicodedata.normalize("NFKC", answer)
    normalized = normalized.casefold()
    normalized = " ".join(normalized.split())
    return normalized


class UserRecoveryQuestionModel(
    ApplicationModel,
    UpdateMixinModel,
    UserModel.Reference,
    metaclass=ModelMeta,
):
    Manager: ClassVar[Type["UserRecoveryQuestionManager"]] = None  # type: ignore[assignment]
    question: str = Field(..., description="Recovery question")
    # H-3 — the bcrypt hash of the answer must NEVER appear in any
    # response. Recovery answers have low entropy and crack offline, so the
    # field is write-only: excluded from every serialization and from
    # GraphQL types; verification reads the attribute. Optional because a
    # response never carries it: REST re-validates responses against this
    # model, and a required write-only field would fail that.
    answer: Optional[str] = Field(
        None,
        exclude=True,
        description="Hashed answer to recovery question (write-only)",
    )

    table_comment: ClassVar[str] = (
        "Security questions for account recovery when a user forgets their password"
    )

    class Create(BaseModel, UserModel.Reference.ID):
        question: str = Field(..., description="Recovery question")
        answer: str = Field(
            ..., description="Answer to recovery question (will be hashed)"
        )

    class Update(BaseModel):
        question: Optional[str] = Field(None, description="Recovery question")
        answer: Optional[str] = Field(
            None, description="Answer to recovery question (will be hashed)"
        )

    class Search(ApplicationModel.Search, UserModel.Reference.ID.Search):
        question: Optional[StringSearchModel] = None


class UserRecoveryQuestionManager(AbstractBLLManager, RouterMixin):
    _model = UserRecoveryQuestionModel
    prefix: ClassVar[Optional[str]] = "/v1/user/recovery-questions"
    tags: ClassVar[Optional[List[str]]] = ["Account Recovery"]
    auth_type: ClassVar[AuthType] = AuthType.JWT
    # H-3 — limit the surface to the operations a user actually needs.
    # LIST answers the requester's own questions (a client shows, changes
    # and removes them): ``answer`` is write-only, so no response carries
    # it, and no filter or sort may name it (a filter on the hash would
    # read it out a prefix at a time). SEARCH stays off.
    routes_to_register: ClassVar[List[RouteType]] = [
        RouteType.CREATE,
        RouteType.UPDATE,
        RouteType.DELETE,
        RouteType.GET,
        RouteType.LIST,
    ]
    # A user may only set their own recovery questions; ROOT bypasses.
    _CALLER_OWNED_FIELDS: ClassVar[tuple] = ("user_id",)

    @staticmethod
    def _refuse_answer_query(kwargs: Dict[str, Any]) -> None:
        """A filter or sort on the answer is refused: one on its hash reads
        it out a prefix at a time (``answer__sw``)."""
        if "answer" in kwargs:
            refuse_write_only(UserRecoveryQuestionModel, ["answer"], "filter")
        if kwargs.get("sort_by") == "answer":
            refuse_write_only(UserRecoveryQuestionModel, ["answer"], "sort_by")

    def list(self, *args: Any, **kwargs: Any) -> Any:
        """The requester's own questions (ROOT's too: it lists its own)."""
        self._refuse_answer_query(kwargs)
        kwargs["filters"] = [
            *(kwargs.get("filters") or []),
            self.DB.user_id == self.requester.id,
        ]
        return super().list(*args, **kwargs)

    def count(self, **kwargs: Any) -> int:
        """Counts what :meth:`list` answers (a page total)."""
        self._refuse_answer_query(kwargs)
        return super().count(**{**kwargs, "user_id": self.requester.id})

    def create(self, **kwargs):
        if "answer" in kwargs:
            answer = kwargs.pop("answer")
            normalized_answer = _normalize_answer(answer)
            salt = bcrypt.gensalt(rounds=_BCRYPT_ROUNDS)
            kwargs["answer"] = bcrypt.hashpw(normalized_answer.encode(), salt).decode()
        return super().create(**kwargs)

    def update(self, id: str, **kwargs):
        if "answer" in kwargs:
            answer = kwargs.pop("answer")
            normalized_answer = _normalize_answer(answer)
            salt = bcrypt.gensalt(rounds=_BCRYPT_ROUNDS)
            kwargs["answer"] = bcrypt.hashpw(normalized_answer.encode(), salt).decode()
        return super().update(id, **kwargs)


UserRecoveryQuestionModel.Manager = UserRecoveryQuestionManager


# ---------------------------------------------------------------------------
# Merge participation
# ---------------------------------------------------------------------------


# Recovery answers are personal: a deleted account's go with it (answers
# wiped), and a merge drops the absorbed account's rather than let the
# survivor pass recovery with answers someone else gave.
# The answer column is NOT NULL: wiped to "", which no bcrypt check matches.
RECOVERY_ANSWERS = register_authenticator(
    "auth_recovery_questions", UserRecoveryQuestionModel, secrets=(("answer", ""),)
)


def register_merge_participation() -> None:
    RECOVERY_ANSWERS.join_merges()
