# SPDX-License-Identifier: AGPL-3.0-or-later
"""``Accept: application/json; case=camel``: field names are renamed, data
never is."""

from typing import Any, Dict, List, Optional, Union

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.responses import PlainTextResponse, Response
from fastapi.testclient import TestClient
from pydantic import BaseModel, ConfigDict

from zephyrex.lib.ContentNegotiation import (
    ContentNegotiationMiddleware,
    resolve_field_case,
)
from zephyrex.lib.FieldCase import in_case, renamed

CAMEL = {"Accept": "application/json; case=camel"}


class Line(BaseModel):
    line_number: int
    sent_headers: Dict[str, str] = {}


class Order(BaseModel):
    first_name: str
    order_lines: List[Line] = []
    run_inputs: Optional[Dict[str, Any]] = None
    lines_by_name: Dict[str, Line] = {}


class Open(BaseModel):
    model_config = ConfigDict(extra="allow")
    known_field: int


class One(BaseModel):
    order_entry: Order


class Many(BaseModel):
    order_entries: List[Order]


ORDER = {
    "first_name": "a_b",
    "order_lines": [{"line_number": 1, "sent_headers": {"x_y": "z"}}],
    "run_inputs": {"my_key": {"deep_key": 1}, "a_list": [{"in_list": 1}]},
    "lines_by_name": {"row_one": {"line_number": 2, "sent_headers": {}}},
}
CAMEL_ORDER = {
    "firstName": "a_b",
    "orderLines": [{"lineNumber": 1, "sentHeaders": {"x_y": "z"}}],
    "runInputs": {"my_key": {"deep_key": 1}, "a_list": [{"in_list": 1}]},
    "linesByName": {"row_one": {"lineNumber": 2, "sentHeaders": {}}},
}


@pytest.mark.parametrize(
    "case, expected",
    [
        ("snake", "created_by_id"),
        ("camel", "createdById"),
        ("pascal", "CreatedById"),
        ("kebab", "created-by-id"),
        ("scream", "CREATED_BY_ID"),
    ],
)
def test_each_case(case, expected):
    assert in_case("created_by_id", case) == expected


@pytest.mark.parametrize(
    "key", ["7e1c-4b_a", "X_Header", "already", "with space_x", "a__b", "", "_"]
)
def test_what_is_not_written_like_a_field_name_stays(key):
    assert in_case(key, "camel") == key


def test_a_leading_underscore_stays():
    assert in_case("_page_links", "camel") == "_pageLinks"


def test_names_are_renamed_and_data_is_not():
    assert renamed(ORDER, "camel", (Order,)) == CAMEL_ORDER
    either = (Union[One, Many],)
    assert renamed({"order_entry": ORDER}, "camel", either) == {
        "orderEntry": CAMEL_ORDER
    }
    assert renamed({"order_entries": [ORDER]}, "camel", either) == {
        "orderEntries": [CAMEL_ORDER]
    }


def test_a_field_a_model_does_not_declare():
    # Beside a closed model it is the framework's (pagination, an include).
    sent = {"order_entry": ORDER, "next_page": {"page_size": 5}}
    assert renamed(sent, "camel", (One,))["nextPage"] == {"pageSize": 5}
    # In one that takes any field it is what someone stored.
    kept = {"known_field": 1, "their_field": {"x_y": 1}}
    assert renamed(kept, "camel", (Open,)) == {
        "knownField": 1,
        "their_field": {"x_y": 1},
    }


def test_two_fields_never_become_one():
    assert renamed({"line_1": "a", "line1": "b"}, "camel") == {
        "line_1": "a",
        "line1": "b",
    }


@pytest.mark.parametrize(
    "accept, case",
    [
        (None, "snake"),
        ("*/*", "snake"),
        ("application/json", "snake"),
        ("application/json; case=camel", "camel"),
        ("application/yaml;CASE=Kebab;q=0.5", "kebab"),
        ("application/json;q=0.1;case=camel, application/yaml", "snake"),
        ("application/scim+json; case=camel", "snake"),
        ("application/json; case=shouting", None),
    ],
)
def test_the_case_is_the_chosen_entrys(accept, case):
    assert resolve_field_case(accept) == case


@pytest.fixture
def client() -> TestClient:
    app = FastAPI()
    app.add_middleware(ContentNegotiationMiddleware)

    @app.get("/order", response_model=Order)
    def order() -> Any:
        return ORDER

    @app.get("/refused", response_model=Order)
    def refused() -> Any:
        raise HTTPException(status_code=409, detail={"error_kind": "taken"})

    @app.get("/file")
    def file() -> Any:
        return PlainTextResponse('{"first_name": 1}')

    @app.get("/scim")
    def scim() -> Any:
        return Response('{"first_name": 1}', media_type="application/scim+json")

    return TestClient(app)


def test_over_http(client):
    assert client.get("/order").json() == ORDER
    answer = client.get("/order", headers=CAMEL)
    assert answer.json() == CAMEL_ORDER
    assert answer.headers["content-type"] == "application/json"
    assert int(answer.headers["content-length"]) == len(answer.content)
    assert client.get("/refused", headers=CAMEL).json() == {
        "detail": {"errorKind": "taken"}
    }
    yaml = client.get("/order", headers={"Accept": "application/yaml; case=camel"})
    assert "firstName: a_b" in yaml.text and "my_key" in yaml.text


def test_only_plain_json_is_touched(client):
    for path in ("/file", "/scim"):
        assert client.get(path, headers=CAMEL).text == '{"first_name": 1}'


def test_a_case_there_is_not_is_406(client):
    answer = client.get("/order", headers={"Accept": "application/json; case=shouting"})
    assert answer.status_code == 406


def test_the_apps_own_records(server, admin_a, team_a):
    headers = {"Authorization": f"Bearer {admin_a.jwt}"}
    plain = server.get("/v1/team", headers=headers)
    camel = server.get("/v1/team", headers={**headers, **CAMEL})
    assert plain.status_code == camel.status_code == 200, camel.text
    team, same = plain.json()["teams"][0], camel.json()["teams"][0]
    assert same["createdAt"] == team["created_at"]
    assert "created_at" not in same
    assert same["id"] == team["id"]
