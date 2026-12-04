# SPDX-License-Identifier: AGPL-3.0-or-later
"""GraphiQL and introspection only in development: a production app served
GraphiQL publicly on Strawberry's defaults (security audit, 2026-12-04)."""

import pytest
import strawberry

from zephyrex.lib.Environment import graphql_developer_tools


@pytest.mark.parametrize(
    "environment, expected",
    [
        ("production", False),
        ("staging", False),
        ("development", True),
        ("local", True),
        ("ci", True),
    ],
)
def test_dev_tools_follow_the_environment(monkeypatch, environment, expected):
    monkeypatch.delenv("GRAPHQL_DEV_TOOLS", raising=False)
    monkeypatch.setenv("ENVIRONMENT", environment)
    assert graphql_developer_tools() is expected


@pytest.mark.parametrize("raw, expected", [("true", True), ("false", False)])
def test_the_switch_overrides_the_environment(monkeypatch, raw, expected):
    monkeypatch.setenv("ENVIRONMENT", "production" if expected else "local")
    monkeypatch.setenv("GRAPHQL_DEV_TOOLS", raw)
    assert graphql_developer_tools() is expected


@pytest.mark.parametrize("environment, ide", [("production", False), ("local", True)])
def test_get_graphql_in_a_browser_serves_the_ide_only_in_development(
    monkeypatch, environment, ide
):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from strawberry.fastapi import GraphQLRouter

    from zephyrex.lib.Environment import graphql_router_options

    @strawberry.type
    class Query:
        @strawberry.field
        def ping(self) -> str:
            return "pong"

    monkeypatch.delenv("GRAPHQL_DEV_TOOLS", raising=False)
    monkeypatch.setenv("ENVIRONMENT", environment)
    app = FastAPI()
    app.include_router(
        GraphQLRouter(
            schema=strawberry.Schema(query=Query), **graphql_router_options()
        ),
        prefix="/graphql",
    )
    with TestClient(app) as client:
        page = client.get("/graphql", headers={"Accept": "text/html"})
        assert ("GraphiQL" in page.text) is ide
        if not ide:
            assert page.status_code != 200 or "text/html" not in page.headers.get(
                "content-type", ""
            )
        answer = client.post("/graphql", json={"query": "{ ping }"})
        assert answer.json()["data"] == {"ping": "pong"}
