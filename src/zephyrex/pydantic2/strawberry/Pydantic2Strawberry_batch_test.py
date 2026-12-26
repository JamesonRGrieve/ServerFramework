# SPDX-License-Identifier: AGPL-3.0-or-later
"""Generated GraphQL batch create (SFO #17): ``create<Model>Batch`` creates
each item as REST's batch create does. An item that fails is answered in its
own outcome and the others go on; a batch over ``MAX_BATCH_SIZE`` is refused
before anything is created."""

import asyncio
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest
from fastapi import HTTPException
from graphql import GraphQLError
from pydantic import BaseModel

from zephyrex.pydantic2.fastapi.limits import MAX_BATCH_SIZE
from zephyrex.pydantic2.registry import ModelRegistry
from zephyrex.pydantic2.strawberry.manager import (
    BatchCreateOutcome,
    GraphQLManager,
)


class ShelfModel(BaseModel):
    id: str
    name: str


class _Info:
    def __init__(self, context: Dict[str, Any]) -> None:
        self.context = context


INFO = {"requester_id": "req-1"}


def _setup():
    created: List[Dict[str, Any]] = []

    class ShelfManager:
        Model = ShelfModel

        def __init__(self, model_registry=None, requester_id=None):
            self.requester = SimpleNamespace(
                id=requester_id, has_permission=lambda permission: True
            )

        def create(self, **fields):
            if fields.get("name") == "bad":
                raise HTTPException(status_code=422, detail="name is not bad")
            created.append(fields)
            return ShelfModel(id=f"s{len(created)}", name=fields["name"])

    registry = ModelRegistry()
    registry.bind(ShelfModel)
    registry._locked = True
    graphql = GraphQLManager(registry)
    input_type = graphql._create_input_type_from_model(ShelfModel, "Create")
    graphql._add_batch_create_mutation_resolver(
        "createShelfBatch", ShelfManager, input_type
    )
    resolver = graphql._mutation_fields["createShelfBatch"].base_resolver.wrapped_func

    def item(name: str) -> Any:
        return input_type(
            **{**{field: None for field in input_type.__annotations__}, "name": name}
        )

    return resolver, item, created


def test_each_item_is_created_and_answered_with_its_id():
    resolver, item, created = _setup()
    outcomes = asyncio.run(
        resolver(input=[item("one"), item("two")], info=_Info(dict(INFO)))
    )
    assert [(o.index, o.outcome, o.id) for o in outcomes] == [
        (0, "created", "s1"),
        (1, "created", "s2"),
    ]
    assert [fields["name"] for fields in created] == ["one", "two"]


def test_a_failing_item_is_answered_in_its_outcome_and_the_rest_go_on():
    resolver, item, created = _setup()
    outcomes = asyncio.run(
        resolver(input=[item("one"), item("bad"), item("three")], info=_Info(INFO))
    )
    assert outcomes[1] == BatchCreateOutcome(
        index=1, outcome="error", status_code=422, message="name is not bad"
    )
    assert [o.outcome for o in outcomes] == ["created", "error", "created"]
    assert [fields["name"] for fields in created] == ["one", "three"]


def test_a_batch_over_the_limit_is_refused_before_anything_is_created():
    resolver, item, created = _setup()
    with pytest.raises(GraphQLError, match=f"at most {MAX_BATCH_SIZE} items"):
        asyncio.run(
            resolver(
                input=[item(f"n{i}") for i in range(MAX_BATCH_SIZE + 1)],
                info=_Info(dict(INFO)),
            )
        )
    assert created == []
