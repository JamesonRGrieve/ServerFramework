# SPDX-License-Identifier: AGPL-3.0-or-later
"""``GET /v1/user/recovery-questions`` lists the requester's own questions.

H-3 dropped the LIST because its DTO carried the answer's bcrypt hash, and
without it a client could not show, change or remove a user's questions.
The answer is write-only now, so the LIST is back: the requester's own
questions only (ROOT's too), each with its id, question and timestamps and
never the answer. No filter or sort may name the answer: a filter on the
hash (``answer__sw``) would read it out a prefix at a time."""

from typing import Any, Dict, Iterator, List

import pytest
from fastapi import HTTPException

from zephyrex.extensions.auth_recovery_questions.BLL_Recovery_Questions import (
    UserRecoveryQuestionManager,
)
from zephyrex.lib.Environment import env
from zephyrex.testing.factories import create_user

URL = "/v1/user/recovery-questions"
SECRET_KEYS = {"answer", "answer_hash"}


def _headers(user: Any) -> Dict[str, str]:
    return {"Authorization": f"Bearer {user.jwt}"}


def _ask(server: Any, user: Any, question: str, answer: str = "Rex") -> str:
    created = server.post(
        URL,
        json={
            "user_recovery_question": {
                "user_id": user.id,
                "question": question,
                "answer": answer,
            }
        },
        headers=_headers(user),
    )
    assert created.status_code == 201, created.text
    question_id: str = created.json()["user_recovery_question"]["id"]
    return question_id


def _list(server: Any, user: Any, **params: Any) -> Any:
    return server.get(URL, params=params, headers=_headers(user))


def _questions(server: Any, user: Any, **params: Any) -> List[Dict[str, Any]]:
    response = _list(server, user, **params)
    assert response.status_code == 200, response.text
    rows: List[Dict[str, Any]] = response.json()["user_recovery_questions"]
    return rows


def _keys(value: Any) -> Iterator[str]:
    if isinstance(value, dict):
        for key, inner in value.items():
            yield key
            yield from _keys(inner)
    elif isinstance(value, list):
        for inner in value:
            yield from _keys(inner)


@pytest.mark.security
class TestRecoveryQuestionList:
    def test_the_list_is_the_caller_s_own_questions(self, server: Any) -> None:
        mine, theirs = create_user(server), create_user(server)
        own = {_ask(server, mine, "First pet?"), _ask(server, mine, "First car?")}
        other = _ask(server, theirs, "Home town?")

        rows = _questions(server, mine)
        assert {row["id"] for row in rows} == own
        assert {row["id"] for row in _questions(server, theirs)} == {other}
        for row in rows:
            assert {"id", "question", "created_at", "updated_at"} <= set(row)
            assert row["user_id"] == mine.id

    def test_no_answer_nor_hash_is_anywhere_in_the_body(self, server: Any) -> None:
        user = create_user(server)
        _ask(server, user, "First pet?", answer="Rex")
        response = _list(server, user)
        assert response.status_code == 200, response.text
        assert not SECRET_KEYS & set(_keys(response.json()))
        assert "$2b$" not in response.text  # no bcrypt hash, under any key
        assert "rex" not in response.text.lower()

    def test_a_filter_on_the_answer_is_refused(self, server: Any) -> None:
        user = create_user(server)
        _ask(server, user, "First pet?")
        for params in (
            {"answer__eq": "rex"},
            {"answer__sw": "$2b$"},
            {"answer__inc": "a"},
            {"sort_by": "answer"},
        ):
            refused = _list(server, user, **params)
            assert refused.status_code == 422, (params, refused.text)
            assert "$2b$" not in refused.text

    def test_another_user_s_questions_never_appear(self, server: Any) -> None:
        mine, theirs = create_user(server), create_user(server)
        _ask(server, theirs, "Home town?")
        assert _questions(server, mine) == []
        assert _questions(server, mine, user_id__eq=theirs.id) == []
        assert _questions(server, mine, user_id=theirs.id) == []

    def test_root_lists_only_its_own_and_never_an_answer(
        self, server: Any, model_registry: Any
    ) -> None:
        user = create_user(server)
        theirs = _ask(server, user, "Home town?")
        root = UserRecoveryQuestionManager(
            requester_id=env("ROOT_ID"), model_registry=model_registry
        )
        rows = root.list()
        assert theirs not in {row.id for row in rows}
        for row in rows:
            assert "answer" not in row.model_dump()
        with pytest.raises(HTTPException) as refused:
            root.list(answer={"sw": "$2b$"})
        assert refused.value.status_code == 422
