# SPDX-License-Identifier: AGPL-3.0-or-later
"""A validation failure found by hand answers as a model's failure does
(SFO #19): 422, the error envelope, Pydantic's ``{type, loc, msg}``."""

import pytest
from fastapi import HTTPException
from pydantic import BaseModel, ValidationError

from zephyrex.lib.ValidationErrors import (
    MISSING,
    field_error,
    field_errors,
    validation_entry,
)
from zephyrex.pydantic2.fastapi.resource import handle_resource_operation_error


class _Body(BaseModel):
    team_id: str


def _model_failure() -> HTTPException:
    """What the routes answer for a body ``_Body`` refuses."""
    try:
        _Body.model_validate({})
    except ValidationError as err:
        with pytest.raises(HTTPException) as answered:
            handle_resource_operation_error(err)
        return answered.value
    raise AssertionError("the body validated")


def test_a_field_error_is_a_422_naming_where_and_why() -> None:
    error = field_error(("body", "team_id"), "Team ID is required", MISSING)
    assert error.status_code == 422
    assert error.detail == {
        "message": "Team ID is required",
        "code": "validation_error",
        "errors": [
            {
                "type": "missing",
                "loc": ["body", "team_id"],
                "msg": "Team ID is required",
            }
        ],
    }


def test_it_answers_in_the_shape_a_model_failure_does() -> None:
    manual = field_error(("team_id",), "Field required", MISSING)
    model = _model_failure()
    assert manual.status_code == model.status_code
    assert isinstance(model.detail, dict) and isinstance(manual.detail, dict)
    assert manual.detail.keys() == model.detail.keys()
    assert manual.detail["code"] == model.detail["code"]
    # Its message is the check's own words, which a client shows.
    assert manual.detail["message"] == "Field required"
    (made,) = manual.detail["errors"]
    (found,) = model.detail["errors"]
    assert {"type", "loc", "msg"} <= found.keys()
    assert {key: found[key] for key in ("type", "msg")} == {
        key: made[key] for key in ("type", "msg")
    }
    assert list(found["loc"]) == made["loc"]


def test_several_failures_answer_together() -> None:
    error = field_errors(
        [
            validation_entry(("body", "invitation_code"), "Give exactly one"),
            validation_entry(("body", "invitee_id"), "Give exactly one"),
        ]
    )
    assert isinstance(error.detail, dict)
    assert [entry["loc"] for entry in error.detail["errors"]] == [
        ["body", "invitation_code"],
        ["body", "invitee_id"],
    ]
    assert all(entry["type"] == "value_error" for entry in error.detail["errors"])
    assert error.detail["message"] == "Give exactly one; Give exactly one"


def test_a_route_passes_it_on_unchanged() -> None:
    """The routes' error mapping wraps a bare string, never an envelope."""
    error = field_error(("query", "cursor"), "Invalid cursor")
    with pytest.raises(HTTPException) as answered:
        handle_resource_operation_error(error)
    assert answered.value.status_code == 422
    assert answered.value.detail == error.detail
