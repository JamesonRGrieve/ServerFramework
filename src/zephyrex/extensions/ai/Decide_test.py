# SPDX-License-Identifier: AGPL-3.0-or-later
"""The decide protocol, held to the contract cases (Decide_cases.json, a copy
of zephyrex-rpg's contract/decide-cases.json), and ``EXT_AI.decide`` asking
a decider over a local stand-in."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict

import pytest

from zephyrex.extensions.ai.Decide import (
    answer_scores,
    batch_questions,
    checked_questions,
    decide_message,
    read_answers,
)
from zephyrex.extensions.ai.EXT_AI import EXT_AI
from zephyrex.extensions.ai.PRV_OpenAICompatible import PRV_OpenAICompatible_AI
from zephyrex.extensions.ExternalErrors import InvalidInputExternalError
from zephyrex.lib.Environment import env

CASES = json.loads((Path(__file__).parent / "Decide_cases.json").read_text())
JSON = {"Content-Type": "application/json"}


@pytest.mark.parametrize("case", CASES["build"], ids=lambda c: c["name"])
def test_build_case(case: Dict[str, Any]):
    assert decide_message(case["state"], case["questions"]) == case["message"]


@pytest.mark.parametrize("case", CASES["parse"], ids=lambda c: c["name"])
def test_parse_case(case: Dict[str, Any]):
    questions = checked_questions(case["questions"])
    assert read_answers(questions, case["content"]) == case["answers"]


@pytest.mark.parametrize("case", CASES["batch"], ids=lambda c: c["name"])
def test_batch_case(case: Dict[str, Any]):
    assert (
        batch_questions(
            case["state_characters"], case["question_characters"], case["budget"]
        )
        == case["batches"]
    )


SPEAKER = {
    "type": "choice",
    "instructions": "Who speaks next?",
    "criteria": {"Inquisitor": "The one in red", "Guard": "The one with a lasgun"},
}


@pytest.mark.parametrize(
    "questions",
    [
        {},
        None,
        {"q": {"type": "choice", "instructions": "One?", "criteria": ["Only"]}},
        {"q": {"type": "choice", "instructions": "Same?", "criteria": ["A", "A"]}},
        {"q": {"type": "score", "instructions": "Level?", "criteria": ["low"]}},
        {"q": {"type": "choice", "instructions": "", "criteria": ["A", "B"]}},
        {"q": {"type": "guess", "instructions": "What?"}},
        {"q": {"type": "choice", "instructions": "Which?", "criteria": {"A": 1}}},
    ],
)
def test_a_malformed_question_is_refused(questions: Any):
    with pytest.raises(InvalidInputExternalError):
        checked_questions(questions)


def test_a_choice_is_read_by_argmax_over_its_scores():
    questions = checked_questions({"speaker": SPEAKER})
    content = json.dumps(
        {
            "answers": {
                "speaker": {
                    "type": "choice",
                    "choice": "Inquisitor",
                    "probabilities": {"Inquisitor": 0.3, "Guard": 0.7, "Emperor": 0.9},
                }
            }
        }
    )
    assert read_answers(questions, content) == {
        "speaker": {"choice": "Guard", "probability": 0.7}
    }
    assert answer_scores(questions, content) == {
        "speaker": {"Inquisitor": 0.3, "Guard": 0.7}
    }


class TestTheAbility:
    REPLY = {
        "model": "strands-e2b-v2",
        "choices": [
            {
                "message": {
                    "content": json.dumps(
                        {
                            "answers": {
                                "speaker": {
                                    "type": "choice",
                                    "probabilities": {
                                        "Inquisitor": 0.2,
                                        "Guard": 0.8,
                                    },
                                },
                                "fight": {"type": "noul", "noul": 1.4},
                            }
                        }
                    )
                },
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 50, "completion_tokens": 9},
    }

    @pytest.fixture
    def server(self, local_http_server):
        return local_http_server(
            {"/v1/chat/completions": (200, JSON, json.dumps(self.REPLY).encode())}
        )

    @pytest.fixture
    def decider(self, provider_instance, rotation_over, monkeypatch, server):
        instance = provider_instance(
            PRV_OpenAICompatible_AI,
            model_name="strands-e2b-v2",
            settings={"base_url": f"{server.base_url}/v1"},
        )
        monkeypatch.setattr(EXT_AI, "_root_rotation_cache", rotation_over(instance))
        return instance

    async def test_one_chat_asks_every_question(self, server, decider):
        result = await EXT_AI.decide(
            "The guard grips his lasgun.",
            {"speaker": SPEAKER, "fight": {"type": "noul", "instructions": "Fight?"}},
            instance_ids=[str(decider.id)],
            params={"temperature": 0},
            requester_id=env("SYSTEM_ID"),
        )
        assert result == {
            "answers": {
                "speaker": {"choice": "Guard", "probability": 0.8},
                "fight": None,
            },
            "scores": {"speaker": {"Inquisitor": 0.2, "Guard": 0.8}},
            "model": "strands-e2b-v2",
            "usage": {"input_tokens": 50, "output_tokens": 9},
        }
        assert len(server.requests) == 1
        body = json.loads(server.requests[0].body)
        assert body["response_format"] == {"type": "json_object"}
        assert body["temperature"] == 0
        [message] = body["messages"]
        assert message["role"] == "user"
        assert json.loads(message["content"]) == {
            "state": "The guard grips his lasgun.",
            "questions": {
                "speaker": SPEAKER,
                "fight": {"type": "noul", "instructions": "Fight?"},
            },
        }

    async def test_a_budget_splits_the_questions_into_requests(self, server, decider):
        result = await EXT_AI.decide(
            "x" * 400,
            {"speaker": SPEAKER, "fight": {"type": "noul", "instructions": "Fight?"}},
            token_budget=120,
            requester_id=env("SYSTEM_ID"),
        )
        assert len(server.requests) == 2
        asked = [
            list(json.loads(json.loads(r.body)["messages"][0]["content"])["questions"])
            for r in server.requests
        ]
        assert sorted(asked) == [["fight"], ["speaker"]]
        assert list(result["answers"]) == ["speaker", "fight"]
        assert result["usage"] == {"input_tokens": 100, "output_tokens": 18}

    async def test_a_bad_question_asks_nothing(self, server, decider):
        with pytest.raises(InvalidInputExternalError):
            await EXT_AI.decide(
                "A tea party.",
                {"q": {"type": "choice", "instructions": "?", "criteria": ["A"]}},
                requester_id=env("SYSTEM_ID"),
            )
        assert server.requests == []
