# SPDX-License-Identifier: AGPL-3.0-or-later
"""The decide protocol: questions over a scene put to a calibrated decision
model (strands-e2b-v2, d1-2b) as one chat completion whose last user
message is ``{state, questions}``, answered with ``{answers}``.

Three kinds of question, each keyed by the caller's name for it:

* ``choice``: ``{"type": "choice", "instructions", "criteria"}``, where
  ``criteria`` is the options, a list or an object of option → description.
  Answered ``{"choice", "probability"}``: the option the decider scores
  highest (argmax over its ``probabilities``), else the one it names.
* ``noul``: ``{"type": "noul", "instructions"}``, a yes/no question,
  answered ``{"probability"}`` that it is so.
* ``score``: ``{"type": "score", "instructions", "criteria"}``, where
  ``criteria`` is the levels in order, answered ``{"level", "index"}``.

A decision model only ever chooses among the options the caller supplies:
an answer outside them, a probability outside 0..1, a missing answer or one
of the wrong kind is refused (None), never used. A choice or a score with
fewer than two options is refused before anything is asked.
"""

import json
import math
from collections.abc import Mapping, Sequence
from typing import Any

from zephyrex.extensions.ExternalErrors import InvalidInputExternalError

QUESTION_TYPES = ("choice", "noul", "score")
MIN_OPTIONS = 2
# About four characters to a token: the estimate a request's budget is counted in.
CHARACTERS_PER_TOKEN = 4
# The request field that asks the decider for a JSON object.
JSON_RESPONSE_FORMAT = {"type": "json_object"}


def _options(criteria: Sequence[str] | Mapping[str, str]) -> dict[str, str]:
    if isinstance(criteria, Mapping):
        return {str(name): str(text) for name, text in criteria.items()}
    return {str(name): "" for name in criteria}


def checked_questions(questions: Any) -> dict[str, dict[str, Any]]:
    """``questions`` as the protocol sends them, or an invalid-input error:
    each a known kind with instructions, a choice's options as option →
    description, at least two options to a choice or a score."""
    if not isinstance(questions, Mapping) or not questions:
        raise InvalidInputExternalError("questions is a non-empty object")
    wire: dict[str, dict[str, Any]] = {}
    for key, question in questions.items():
        if not isinstance(key, str) or not isinstance(question, Mapping):
            raise InvalidInputExternalError("each question is an object, by its name")
        kind = question.get("type")
        if kind not in QUESTION_TYPES:
            raise InvalidInputExternalError(
                f"question {key!r}: type is one of {', '.join(QUESTION_TYPES)}"
            )
        instructions = question.get("instructions")
        if not isinstance(instructions, str) or not instructions.strip():
            raise InvalidInputExternalError(f"question {key!r} has instructions")
        if kind == "noul":
            wire[key] = {"type": "noul", "instructions": instructions}
            continue
        criteria = question.get("criteria")
        if kind == "choice" and isinstance(criteria, Mapping):
            valid = all(
                isinstance(n, str) and isinstance(t, str) for n, t in criteria.items()
            )
        else:
            valid = isinstance(criteria, list) and all(
                isinstance(n, str) for n in criteria
            )
        if not valid or criteria is None or len(set(criteria)) < MIN_OPTIONS:
            raise InvalidInputExternalError(
                f"question {key!r}: criteria are at least {MIN_OPTIONS} distinct "
                "options (a choice's may be option → description)"
            )
        wire[key] = {
            "type": kind,
            "instructions": instructions,
            "criteria": _options(criteria) if kind == "choice" else list(criteria),
        }
    return wire


def decide_message(state: str, questions: Mapping[str, Any]) -> dict[str, Any]:
    """The last user message's object: the scene, and each question in the
    protocol's shape."""
    if not isinstance(state, str):
        raise InvalidInputExternalError("state is text")
    return {"state": state, "questions": checked_questions(questions)}


def _is_probability(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
        and 0 <= value <= 1
    )


def _scored(raw: Mapping[str, Any], names: Sequence[str]) -> dict[str, float]:
    given = raw.get("probabilities")
    if not isinstance(given, Mapping):
        return {}
    return {
        name: float(value)
        for name, value in given.items()
        if name in names and _is_probability(value)
    }


def _read_one(question: Mapping[str, Any], raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, Mapping) or raw.get("type") != question["type"]:
        return None
    kind = question["type"]
    if kind == "noul":
        return (
            {"probability": raw["noul"]} if _is_probability(raw.get("noul")) else None
        )
    names = list(_options(question["criteria"]))
    scored = _scored(raw, names)
    best = max(scored, key=lambda name: scored[name]) if scored else None
    if kind == "choice":
        choice = best if best is not None else raw.get("choice")
        if not isinstance(choice, str) or choice not in names:
            return None
        return (
            {"choice": choice, "probability": scored[choice]}
            if choice in scored
            else {"choice": choice}
        )
    if best is not None:
        return {"level": best, "index": names.index(best)}
    # The level by its name, or (as d1-2b answers) by its index into the levels.
    level = raw.get("score")
    if (
        isinstance(level, int)
        and not isinstance(level, bool)
        and 0 <= level < len(names)
    ):
        return {"level": names[level], "index": level}
    if isinstance(level, str) and level in names:
        return {"level": level, "index": names.index(level)}
    return None


def _answers_of(content: Any) -> Mapping[str, Any]:
    try:
        parsed = json.loads(content)
    except (TypeError, ValueError):
        return {}
    answers = parsed.get("answers") if isinstance(parsed, Mapping) else None
    return answers if isinstance(answers, Mapping) else {}


def read_answers(
    questions: Mapping[str, Mapping[str, Any]], content: Any
) -> dict[str, dict[str, Any] | None]:
    """Each question's answer from the reply's content (``questions`` as
    :func:`checked_questions` gives them); None where it is missing,
    malformed or outside the options."""
    answers = _answers_of(content)
    return {key: _read_one(q, answers.get(key)) for key, q in questions.items()}


def answer_scores(
    questions: Mapping[str, Mapping[str, Any]], content: Any
) -> dict[str, dict[str, float]]:
    """Each choice question's score per option offered, as the decider gave
    them: only the options offered, only real probabilities."""
    answers = _answers_of(content)
    scores: dict[str, dict[str, float]] = {}
    for key, question in questions.items():
        raw = answers.get(key)
        if question["type"] == "choice" and isinstance(raw, Mapping):
            found = _scored(raw, list(_options(question["criteria"])))
            if found:
                scores[key] = found
    return scores


def tokens_of(characters: int) -> int:
    """The token estimate of ``characters`` of text."""
    return math.ceil(characters / CHARACTERS_PER_TOKEN)


def batch_questions(
    state_characters: int, question_characters: Sequence[int], budget: int
) -> list[list[int]]:
    """Questions split into requests that each stay within ``budget``
    tokens (the state repeats in each): in order, a question that would
    cross the budget starts the next request, and one too large on its own
    still goes, alone. The questions' indexes, per request."""
    batches: list[list[int]] = []
    current: list[int] = []
    used = tokens_of(state_characters)
    for index, characters in enumerate(question_characters):
        cost = tokens_of(characters)
        if current and used + cost > budget:
            batches.append(current)
            current = []
            used = tokens_of(state_characters)
        current.append(index)
        used += cost
    if current:
        batches.append(current)
    return batches
