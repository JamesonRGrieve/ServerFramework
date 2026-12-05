# SPDX-License-Identifier: AGPL-3.0-or-later
"""Outside development the schema refuses introspection, and a schema that
cannot install that guard is not built.

The guard's import was wrapped in ``except Exception: pass``: had it failed,
production would have served the whole type catalogue.
"""

import pytest
import strawberry.extensions

import zephyrex.lib.Environment as environment
from zephyrex.pydantic2.strawberry.manager import GraphQLManager

INTROSPECT = "{ __schema { queryType { name } } }"


def _build(server):
    return GraphQLManager(server.app.state.model_registry).create_schema()


def test_introspection_is_refused_outside_development(server, monkeypatch):
    monkeypatch.setattr(environment, "graphql_developer_tools", lambda: False)
    result = _build(server).execute_sync(INTROSPECT)
    assert result.errors, result.data


def test_introspection_is_served_in_development(server, monkeypatch):
    monkeypatch.setattr(environment, "graphql_developer_tools", lambda: True)
    result = _build(server).execute_sync(INTROSPECT)
    assert result.errors is None
    assert result.data["__schema"]["queryType"]["name"] == "Query"


def test_a_missing_introspection_guard_fails_the_build(server, monkeypatch):
    monkeypatch.setattr(environment, "graphql_developer_tools", lambda: False)
    monkeypatch.delattr(strawberry.extensions, "DisableIntrospection")
    with pytest.raises(ImportError):
        _build(server)


def test_development_does_not_need_the_guard(server, monkeypatch):
    monkeypatch.setattr(environment, "graphql_developer_tools", lambda: True)
    monkeypatch.delattr(strawberry.extensions, "DisableIntrospection")
    assert _build(server) is not None
