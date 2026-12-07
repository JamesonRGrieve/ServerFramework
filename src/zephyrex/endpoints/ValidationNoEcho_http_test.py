# SPDX-License-Identifier: AGPL-3.0-or-later
"""A 422 for a refused request never echoes what was submitted.

Regression (ZC Core, via Zephyrex Client): the RequestValidationError
handler returned pydantic's errors whole, and each entry carries ``input``
(the submitted value; for a missing field, the whole body) and ``ctx``. A
rejected password, API key or recovery answer came back in the 422 body,
where proxies, devtools and client error logs keep it.

Against the real app's handler: a temporary route whose body has a
write-only key, refused three ways (too short, wrong type, a sibling field
missing so the whole body is the input)."""

import uuid
from typing import Any, Dict, Iterator

import pytest
from fastapi.routing import APIRoute
from pydantic import BaseModel, Field

SECRET = "sk-live-do-not-echo"


class _Enrolment(BaseModel):
    name: str = Field(..., min_length=3)
    api_key: str = Field(..., min_length=40, exclude=True)


@pytest.fixture
def path(server: Any) -> Iterator[str]:
    route_path = f"/zz-validation-echo/{uuid.uuid4().hex}"

    def enrol(body: _Enrolment) -> Dict[str, str]:  # pragma: no cover
        return {"name": body.name}

    server.app.router.add_api_route(route_path, enrol, methods=["POST"])
    try:
        yield route_path
    finally:
        server.app.router.routes[:] = [
            route
            for route in server.app.router.routes
            if not (isinstance(route, APIRoute) and route.path == route_path)
        ]


@pytest.mark.parametrize(
    "body",
    [
        {"name": "abc", "api_key": SECRET},
        {"name": "abc", "api_key": {"nested": SECRET}},
        {"api_key": SECRET},
        {"name": "x", "api_key": SECRET},
    ],
    ids=["too-short", "wrong-type", "sibling-missing", "both"],
)
def test_a_refused_body_is_not_echoed(server: Any, path: str, body: Any) -> None:
    response = server.post(path, json=body)
    assert response.status_code == 422, response.text
    assert SECRET not in response.text
    detail = response.json()["detail"]
    assert detail, response.text
    for entry in detail:
        assert "input" not in entry and "ctx" not in entry, entry
        assert entry["loc"] and entry["msg"] and entry["type"]


def test_the_field_is_still_named(server: Any, path: str) -> None:
    response = server.post(path, json={"name": "abc", "api_key": SECRET})
    assert response.status_code == 422, response.text
    assert ["body", "api_key"] in [entry["loc"] for entry in response.json()["detail"]]


def test_redaction_keeps_only_what_a_client_needs() -> None:
    from zephyrex.app import redacted_validation_errors

    errors = [
        {
            "type": "string_too_short",
            "loc": ("body", "api_key"),
            "msg": "String should have at least 40 characters",
            "input": SECRET,
            "ctx": {"min_length": 40},
            "url": "https://errors.pydantic.dev/2/v/string_too_short",
        },
        "not an entry",
    ]
    assert redacted_validation_errors(errors) == [
        {
            "type": "string_too_short",
            "loc": ("body", "api_key"),
            "msg": "String should have at least 40 characters",
            "url": "https://errors.pydantic.dev/2/v/string_too_short",
        }
    ]
    assert redacted_validation_errors(None) == []
