# SPDX-License-Identifier: AGPL-3.0-or-later
"""``update`` and ``delete`` find the row they write through one helper
(``_write_target``) and still answer as each did on its own: a missing row
is 404, or skipped with ``allow_nonexistent``; criteria matching several
rows are 403 for ``update`` and 500 for ``delete``."""

import uuid
from typing import Any

import pytest
from fastapi import HTTPException

from zephyrex.lib.Environment import env
from zephyrex.logic.BLL_Auth import TeamModel
from zephyrex.testing.factories import create_team, create_user


def _teams(model_registry: Any) -> Any:
    return TeamModel.DB(model_registry.DB.manager.Base)


def test_a_missing_row_is_404_or_skipped(server: Any, model_registry: Any) -> None:
    teams = _teams(model_registry)
    root, missing = env("ROOT_ID"), str(uuid.uuid4())

    for write in (
        lambda **flags: teams.update(
            root, model_registry, new_properties={"name": "x"}, id=missing, **flags
        ),
        lambda **flags: teams.delete(root, model_registry, id=missing, **flags),
    ):
        with pytest.raises(HTTPException) as refused:
            write()
        assert refused.value.status_code == 404
        assert refused.value.detail == f"{teams.__name__} not found"
        assert write(allow_nonexistent=True) is None


def test_several_matching_rows_answer_as_each_write_did(
    server: Any, model_registry: Any
) -> None:
    teams = _teams(model_registry)
    owner = create_user(server)
    for _ in range(2):
        create_team(server, owner.id, name=f"twin {uuid.uuid4().hex[:8]}")
    root = env("ROOT_ID")

    with pytest.raises(HTTPException) as on_update:
        teams.update(
            root,
            model_registry,
            new_properties={"description": "x"},
            created_by_user_id=owner.id,
        )
    assert on_update.value.status_code == 403
    assert on_update.value.detail == (
        f"Permission denied: Multiple {teams.__name__} matched query criteria"
    )

    with pytest.raises(HTTPException) as on_delete:
        teams.delete(root, model_registry, created_by_user_id=owner.id)
    assert on_delete.value.status_code == 500
    assert on_delete.value.detail == f"Multiple {teams.__name__} found"


def test_the_one_matching_row_is_written(server: Any, model_registry: Any) -> None:
    teams = _teams(model_registry)
    owner = create_user(server)
    team = create_team(server, owner.id, name=f"one {uuid.uuid4().hex[:8]}")

    updated = teams.update(
        owner.id,
        model_registry,
        new_properties={"description": "changed"},
        return_type="dict",
        id=team.id,
    )
    assert updated["description"] == "changed"
    assert updated["updated_by_user_id"] == owner.id
