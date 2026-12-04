# SPDX-License-Identifier: AGPL-3.0-or-later
"""``list(partition_by=(column, limit, offset))``: at most ``limit`` rows per
parent, in id order after the first ``offset``, counted among the rows the
read returns, so rows the requester may not see and deleted rows take no
slot."""

import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List

import pytest
from sqlalchemy import Column, ForeignKey, String, update
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.orm import Session, declarative_base

from zephyrex.database.AbstractDatabaseEntity import SoftDeleteMixin, _partition_window
from zephyrex.lib.Environment import env
from zephyrex.logic.BLL_Auth import TeamModel
from zephyrex.testing.factories import add_user_to_team, create_team, create_user


@pytest.fixture
def family(server: Any, model_registry: Any) -> Dict[str, Any]:
    """Three parent teams of five children each, all the owner's."""
    owner = create_user(server)
    tag = uuid.uuid4().hex[:8]
    children: Dict[str, List[str]] = {}
    for p in range(3):
        parent = create_team(server, owner.id, name=f"part {tag} {p}")
        children[parent.id] = sorted(
            create_team(
                server, owner.id, name=f"part {tag} {p}.{c}", parent_id=parent.id
            ).id
            for c in range(5)
        )
    Team = TeamModel.DB(model_registry.DB.manager.Base)
    return {"owner": owner, "children": children, "Team": Team}


def _listed(Team: Any, requester: str, registry: Any, parents, limit, offset=0):
    rows = Team.list(
        requester_id=requester,
        model_registry=registry,
        return_type="db",
        filters=[Team.parent_id.in_(list(parents))],
        partition_by=(Team.parent_id, limit, offset),
    )
    grouped: Dict[str, List[str]] = {}
    for row in rows:
        grouped.setdefault(row.parent_id, []).append(row.id)
    return grouped


def test_at_most_limit_per_parent_in_id_order(family, model_registry) -> None:
    Team, children = family["Team"], family["children"]
    got = _listed(Team, family["owner"].id, model_registry, children, 2)
    assert got == {parent: ids[:2] for parent, ids in children.items()}


def test_the_offset_is_per_parent(family, model_registry) -> None:
    Team, children = family["Team"], family["children"]
    got = _listed(Team, family["owner"].id, model_registry, children, 2, 1)
    assert got == {parent: ids[1:3] for parent, ids in children.items()}
    past = _listed(Team, family["owner"].id, model_registry, children, 2, 5)
    assert past == {}


def test_rows_the_requester_may_not_see_take_no_slot(
    family, server, model_registry
) -> None:
    Team, children = family["Team"], family["children"]
    parent, ids = next(iter(children.items()))
    member = create_user(server)
    for child in ids[2:]:
        add_user_to_team(server, member.id, child, env("USER_ROLE_ID"))
    visible = sorted(
        row.id
        for row in Team.list(
            requester_id=member.id,
            model_registry=model_registry,
            return_type="db",
            parent_id=parent,
        )
    )
    assert ids[0] not in visible and len(visible) >= 3
    got = _listed(Team, member.id, model_registry, [parent], 2)
    assert got == {parent: visible[:2]}


def test_deleted_rows_take_no_slot(family, model_registry) -> None:
    Team, children = family["Team"], family["children"]
    parent, ids = next(iter(children.items()))
    session = model_registry.DB.session()
    try:
        session.execute(
            update(Team)
            .where(Team.id == ids[0])
            .values(deleted_at=datetime.now(timezone.utc))
        )
        session.commit()
    finally:
        session.close()
    got = _listed(Team, family["owner"].id, model_registry, [parent], 2)
    assert got == {parent: ids[1:3]}


_Base = declarative_base()


class _Folder(_Base, SoftDeleteMixin):  # type: ignore[valid-type, misc]
    __tablename__ = "partition_folders"
    id = Column(String, primary_key=True)


class _Note(_Base, SoftDeleteMixin):  # type: ignore[valid-type, misc]
    __tablename__ = "partition_notes"
    id = Column(String, primary_key=True)
    folder_id = Column(String, ForeignKey("partition_folders.id"))


@pytest.mark.parametrize("dialect", [sqlite.dialect(), postgresql.dialect()])
def test_the_window_compiles_for_each_dialect(dialect: Any) -> None:
    window = _partition_window(
        Session(), _Note, [], [_Note.id != "x"], {}, _Note.folder_id, 3, 2
    )
    sql = str(window.compile(dialect=dialect)).lower()
    assert "row_number() over (partition by" in sql
    assert "partition_notes.folder_id order by partition_notes.id" in sql
    assert "rn >" in sql and "rn <=" in sql
