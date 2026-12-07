# SPDX-License-Identifier: AGPL-3.0-or-later
"""``manager.list(per_partition=(field, limit, offset))``: a batch loader's
read of many parents' children, at most ``limit`` per parent, in id order
after the first ``offset``, under the requester's VIEW rule (a child they
may not see takes no slot). The field is named as the model names it and
checked."""

from __future__ import annotations

import uuid
from typing import Any, Dict, List

import pytest
from fastapi import HTTPException

from zephyrex.lib.Environment import env
from zephyrex.logic.BLL_Auth import TeamManager
from zephyrex.testing.factories import add_user_to_team, create_team, create_user


@pytest.fixture
def family(server: Any) -> Dict[str, Any]:
    """Three parent teams of four children each, all the owner's."""
    owner = create_user(server)
    tag = uuid.uuid4().hex[:8]
    children: Dict[str, List[str]] = {}
    for p in range(3):
        parent = create_team(server, owner.id, name=f"batch {tag} {p}")
        children[parent.id] = sorted(
            create_team(
                server, owner.id, name=f"batch {tag} {p}.{c}", parent_id=parent.id
            ).id
            for c in range(4)
        )
    return {"owner": owner, "children": children}


def _batch(
    requester_id: str, registry: Any, parents: Any, limit: int, offset: int = 0
) -> Dict[str, List[str]]:
    with TeamManager(requester_id=requester_id, model_registry=registry) as teams:
        rows = teams.list(
            filters=[teams.DB.parent_id.in_(list(parents))],
            per_partition=("parent_id", limit, offset),
        )
    grouped: Dict[str, List[str]] = {}
    for row in rows:
        grouped.setdefault(str(row.parent_id), []).append(str(row.id))
    return grouped


def test_a_batch_gives_each_parent_at_most_limit_children(
    family: Dict[str, Any], model_registry: Any
) -> None:
    children = family["children"]
    got = _batch(family["owner"].id, model_registry, children, 2)
    assert got == {parent: ids[:2] for parent, ids in children.items()}


def test_the_offset_pages_each_parent(
    family: Dict[str, Any], model_registry: Any
) -> None:
    children = family["children"]
    got = _batch(family["owner"].id, model_registry, children, 2, 2)
    assert got == {parent: ids[2:4] for parent, ids in children.items()}


def test_a_child_the_requester_may_not_see_takes_no_slot(
    family: Dict[str, Any], server: Any, model_registry: Any
) -> None:
    parent, ids = next(iter(family["children"].items()))
    member = create_user(server)
    for child in ids[1:]:
        add_user_to_team(server, member.id, child, env("USER_ROLE_ID"))
    got = _batch(member.id, model_registry, [parent], 2)
    assert ids[0] not in got.get(parent, [])
    assert got == {parent: ids[1:3]}


@pytest.mark.parametrize(
    "per_partition",
    [
        ("no_such_field", 2, 0),
        ("parent_id", 0, 0),
        ("parent_id", 2, -1),
        ("parent_id", True, 0),
        ("parent_id", 2),
    ],
)
def test_a_bad_per_partition_is_refused(
    family: Dict[str, Any], model_registry: Any, per_partition: Any
) -> None:
    with TeamManager(
        requester_id=family["owner"].id, model_registry=model_registry
    ) as teams:
        with pytest.raises(HTTPException) as refused:
            teams.list(per_partition=per_partition)
    assert refused.value.status_code == 422
