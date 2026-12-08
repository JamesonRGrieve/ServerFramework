# SPDX-License-Identifier: AGPL-3.0-or-later
"""rotation_root_links_dedup

Revision ID: rotation_root_links_dedup
Revises: provider_instance_root_scope

Removes the duplicate links the seeder left in root rotations.

``RotationProviderInstanceModel.seed_data`` seeded a ``Root_<Extension>``
rotation's links with no id, name or email, so the seeder's existence
check never ran for them and every boot added the set again: a rotation
grew one link per configured provider per restart (gate sf-providers-07,
at fc6942ba: one configured provider, 1 link after the first boot, 2
after the second). The seeder now gives each link a stable id and seeds
a rotation only while it has none; this cleans up what it left before.

For each root rotation (named ``Root_`` and its extension's name, each
``_``-separated part PascalCased by ``Naming.pascalcase`` (stringcase's rule), the rule of
``BLL_Providers.root_rotation_name``, frozen here), its live links are
grouped by provider instance. The oldest of each group (earliest
``created_at``, then smallest id) is kept; a live link whose parent is one
of the others is pointed at the kept one, so no chain breaks; the others
are soft-deleted by SYSTEM (``deleted_at``, ``deleted_by_user_id``), so
they stay restorable. A rotation an operator made is never touched, nor
the order of the links a root rotation keeps.

Idempotent: a second run finds no group of more than one. Core SQLAlchemy
only, so it runs alike on SQLite and PostgreSQL. ``downgrade`` does
nothing: the removed rows are still there, soft-deleted.
"""

import logging
from collections import defaultdict
from datetime import datetime, timezone
from typing import Dict, List, Sequence, Tuple, Union

import sqlalchemy as sa
from alembic import op

from zephyrex.lib.Environment import env

revision: str = "rotation_root_links_dedup"
down_revision: Union[str, None] = "provider_instance_root_scope"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

logger = logging.getLogger(__name__)

ROTATIONS_TABLE = "rotations"
LINKS_TABLE = "rotation_provider_instances"
ROOT_PREFIX = "Root_"

_rotations = sa.table(
    ROTATIONS_TABLE,
    sa.column("id", sa.String),
    sa.column("name", sa.String),
    sa.column("deleted_at", sa.DateTime),
)
_links = sa.table(
    LINKS_TABLE,
    sa.column("id", sa.String),
    sa.column("rotation_id", sa.String),
    sa.column("provider_instance_id", sa.String),
    sa.column("parent_id", sa.String),
    sa.column("created_at", sa.DateTime),
    sa.column("deleted_at", sa.DateTime),
    sa.column("deleted_by_user_id", sa.String),
    sa.column("updated_at", sa.DateTime),
    sa.column("updated_by_user_id", sa.String),
)


def is_root_rotation_name(name: str) -> bool:
    """Whether ``name`` is one the seeder gives a root rotation:
    ``Root_`` then PascalCased parts joined by ``_`` (``Root_Email``,
    ``Root_Auth_Mfa``). A user's rotation called ``root_x`` or
    ``Root_my rotation`` is not."""
    if not name.startswith(ROOT_PREFIX):
        return False
    parts = name[len(ROOT_PREFIX) :].split("_")
    return all(part and part[0].isupper() and part.isalnum() for part in parts)


def root_rotation_ids(bind: sa.Connection) -> List[str]:
    rows = bind.execute(
        sa.select(_rotations.c.id, _rotations.c.name).where(
            _rotations.c.name.like(f"{ROOT_PREFIX}%")
        )
    )
    return sorted(str(row.id) for row in rows if is_root_rotation_name(row.name))


def _created_key(row: sa.Row) -> Tuple[bool, datetime, str]:
    created = row.created_at
    return (created is None, created or datetime.min, str(row.id))


def dedupe(bind: sa.Connection) -> Dict[str, int]:
    """Soft-delete the duplicate links of each root rotation, keeping the
    oldest per provider instance; the number removed, by rotation id."""
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    system_id = env("SYSTEM_ID")
    removed: Dict[str, int] = {}
    for rotation_id in root_rotation_ids(bind):
        links = bind.execute(
            sa.select(
                _links.c.id,
                _links.c.provider_instance_id,
                _links.c.parent_id,
                _links.c.created_at,
            ).where(_links.c.rotation_id == rotation_id, _links.c.deleted_at.is_(None))
        ).all()
        groups: Dict[str, List[sa.Row]] = defaultdict(list)
        for link in links:
            groups[str(link.provider_instance_id)].append(link)
        for group in groups.values():
            if len(group) < 2:
                continue
            kept, *extra = sorted(group, key=_created_key)
            extra_ids = [str(link.id) for link in extra]
            parent_of = {str(link.id): link.parent_id for link in links}
            if kept.parent_id is not None and str(kept.parent_id) in extra_ids:
                # The kept link hung under a duplicate of itself: it takes
                # the first parent above that is not one.
                parent = kept.parent_id
                while parent is not None and str(parent) in extra_ids:
                    parent = parent_of.get(str(parent))
                bind.execute(
                    _links.update()
                    .where(_links.c.id == str(kept.id))
                    .values(
                        parent_id=parent, updated_at=now, updated_by_user_id=system_id
                    )
                )
            bind.execute(
                _links.update()
                .where(
                    _links.c.parent_id.in_(extra_ids),
                    _links.c.id.notin_(extra_ids + [str(kept.id)]),
                    _links.c.deleted_at.is_(None),
                )
                .values(
                    parent_id=str(kept.id), updated_at=now, updated_by_user_id=system_id
                )
            )
            bind.execute(
                _links.update()
                .where(_links.c.id.in_(extra_ids))
                .values(deleted_at=now, deleted_by_user_id=system_id)
            )
            removed[rotation_id] = removed.get(rotation_id, 0) + len(extra_ids)
    for rotation_id, count in removed.items():
        logger.info(
            "Root rotation %s: %d duplicate seeded link(s) removed", rotation_id, count
        )
    return removed


def _has_tables(bind: sa.Connection) -> bool:
    inspector = sa.inspect(bind)
    return inspector.has_table(ROTATIONS_TABLE) and inspector.has_table(LINKS_TABLE)


def upgrade() -> None:
    bind = op.get_bind()
    if _has_tables(bind):
        dedupe(bind)


def downgrade() -> None:
    """Nothing to undo: the removed links are soft-deleted, not gone."""
