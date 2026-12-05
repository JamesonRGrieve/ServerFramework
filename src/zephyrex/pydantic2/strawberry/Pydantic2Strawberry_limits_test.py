# SPDX-License-Identifier: AGPL-3.0-or-later
"""What one GraphQL document may ask for: aliases and tokens are bounded,
like depth, before any resolver runs.

Each alias of a list field is its own query, so a few thousand aliases in
one request (well inside the body cap) multiplied the work of a single
call; the parser's token count bounds what an unauthenticated request can
make the server parse and validate.
"""

import pytest

from zephyrex.pydantic2.strawberry.manager import (
    GQL_MAX_ALIASES,
    GQL_MAX_TOKENS,
    GraphQLManager,
)


@pytest.fixture(scope="module")
def schema(server):
    return GraphQLManager(server.app.state.model_registry).create_schema()


def _aliases(count: int) -> str:
    return " ".join(f"a{i}: __typename" for i in range(count))


def _errors(result) -> list:
    return [error.message for error in result.errors or []]


def test_a_query_at_the_alias_limit_runs(schema):
    result = schema.execute_sync("{ %s }" % _aliases(GQL_MAX_ALIASES))
    assert result.errors is None
    assert len(result.data) == GQL_MAX_ALIASES


def test_a_query_over_the_alias_limit_is_refused(schema):
    result = schema.execute_sync("{ %s }" % _aliases(GQL_MAX_ALIASES + 1))
    assert result.data is None
    assert f"{GQL_MAX_ALIASES + 1} aliases found. Allowed: {GQL_MAX_ALIASES}" in (
        _errors(result)
    )


def test_aliases_count_once_per_fragment_spread(schema):
    # Half the limit plus one, spread twice: each spread counts.
    half = GQL_MAX_ALIASES // 2 + 1
    query = (
        "query { ...Many ... on Query { ...Many } }\n"
        "fragment Many on Query { %s }" % _aliases(half)
    )
    result = schema.execute_sync(query)
    assert result.data is None
    assert any("aliases found" in message for message in _errors(result))


def test_a_document_over_the_token_limit_is_refused(schema):
    # Each ``__typename`` field is one token, plus the braces.
    fields = " ".join(["__typename"] * GQL_MAX_TOKENS)
    result = schema.execute_sync("{ %s }" % fields)
    assert result.data is None
    assert any("tokens" in message for message in _errors(result))


def test_a_document_under_the_token_limit_runs(schema):
    # Exactly the limit, in few fields: graphql-core (3.3.2+) compares
    # same-named fields pairwise within a complexity budget, and thousands
    # of bare ``__typename``s exhaust it ("Validation aborted"). That is its
    # own defence, not the token limit under test here.
    result = schema.execute_sync(_document_of(GQL_MAX_TOKENS))
    assert result.errors is None


def test_one_token_over_the_limit_is_refused_by_the_token_limit(schema):
    # The same shape one token longer: refused by our limit, at parse,
    # before graphql-core's own validation budget could be reached.
    result = schema.execute_sync(_document_of(GQL_MAX_TOKENS + 1))
    assert result.data is None
    messages = _errors(result)
    assert any("tokens" in message for message in messages)
    assert "Validation aborted." not in messages


def _document_of(tokens: int) -> str:
    """A ``{ ... }`` document of exactly ``tokens`` tokens, in few fields."""
    field = "__typename @include(if: true) @skip(if: false)"  # 15 tokens
    count, rest = divmod(tokens - 2, 15)
    return "{ %s }" % " ".join([field] * count + ["__typename"] * rest)


def test_the_limits_follow_the_settings(server, monkeypatch):
    monkeypatch.setenv("GQL_MAX_ALIASES", "2")
    monkeypatch.setenv("GQL_MAX_TOKENS", "20")
    tight = GraphQLManager(server.app.state.model_registry).create_schema()

    assert tight.execute_sync("{ %s }" % _aliases(2)).errors is None
    assert "3 aliases found. Allowed: 2" in _errors(
        tight.execute_sync("{ %s }" % _aliases(3))
    )
    over = tight.execute_sync("{ %s }" % " ".join(["__typename"] * 25))
    assert any("tokens" in message for message in _errors(over))


@pytest.mark.parametrize("value", ["0", "-5", "many"])
def test_a_setting_that_is_not_a_positive_number_keeps_the_default(
    server, monkeypatch, value
):
    monkeypatch.setenv("GQL_MAX_ALIASES", value)
    schema = GraphQLManager(server.app.state.model_registry).create_schema()
    assert schema.execute_sync("{ %s }" % _aliases(GQL_MAX_ALIASES)).errors is None
    assert schema.execute_sync("{ %s }" % _aliases(GQL_MAX_ALIASES + 1)).errors
