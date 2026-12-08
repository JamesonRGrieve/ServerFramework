# SPDX-License-Identifier: AGPL-3.0-or-later
"""provider_extensions_dedup

Revision ID: provider_extensions_dedup
Revises: rotation_root_links_dedup

Removes the duplicate provider-extension links the seeder left, and makes
the database refuse new ones.

``ProviderExtensionModel.seed_data`` seeds each link by its provider's and
extension's names, with no id, name or email, so the seeder's existence
check never ran for it and every boot with ``SEED_DATA`` added the whole
set again: one ``provider_extensions`` row per provider and extension per
boot (sf-seed-01: 10 rows after the first seed of an email app, 20 after
the second). The seeder now finds such a row by its columns (997a06b4);
this cleans up what it left before.

The live links are grouped by ``(provider_id, extension_id)``. The oldest
of each group (earliest ``created_at``, then smallest id) is kept. Every
``provider_extension_abilities`` row, deleted or not, that points at one
of the others is pointed at the kept one, and the others are then
deleted outright (not soft-deleted: the index below counts every live
row). A repoint can leave a provider-extension with the same ability
linked twice; those are left alone and their number is logged.
Soft-deleted links are not touched.

Then a partial unique index, ``uq_provider_extensions_live``, on
``(provider_id, extension_id)`` over the rows that are not soft-deleted
(SQLite and PostgreSQL both take the predicate): a deleted link does not
block making it again.

Idempotent: a second run finds no group of more than one. ``downgrade``
drops the index only; the deleted duplicates are not restored.
"""

import logging
from collections import defaultdict
from datetime import datetime
from typing import Dict, List, Sequence, Tuple, Union

import sqlalchemy as sa
from alembic import op

revision: str = "provider_extensions_dedup"
down_revision: Union[str, None] = "rotation_root_links_dedup"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

logger = logging.getLogger(__name__)

LINKS_TABLE = "provider_extensions"
ABILITIES_TABLE = "provider_extension_abilities"
INDEX_NAME = "uq_provider_extensions_live"
LIVE_ROWS = "deleted_at IS NULL"
CHUNK = 500

_links = sa.table(
    LINKS_TABLE,
    sa.column("id", sa.String),
    sa.column("provider_id", sa.String),
    sa.column("extension_id", sa.String),
    sa.column("created_at", sa.DateTime),
    sa.column("deleted_at", sa.DateTime),
)
_abilities = sa.table(
    ABILITIES_TABLE,
    sa.column("id", sa.String),
    sa.column("provider_extension_id", sa.String),
    sa.column("ability_id", sa.String),
    sa.column("deleted_at", sa.DateTime),
)


def _created_key(row: sa.Row) -> Tuple[bool, datetime, str]:
    created = row.created_at
    return (created is None, created or datetime.min, str(row.id))


def _chunks(ids: List[str]) -> List[List[str]]:
    return [ids[start : start + CHUNK] for start in range(0, len(ids), CHUNK)]


def dedupe(bind: sa.Connection) -> Dict[str, int]:
    """Delete the duplicate live links, keeping the oldest of each provider
    and extension; ``removed`` (links deleted), ``repointed`` (ability links
    moved to a kept link) and ``twice`` (ability links that, once moved,
    repeat another live one)."""
    links = bind.execute(
        sa.select(
            _links.c.id,
            _links.c.provider_id,
            _links.c.extension_id,
            _links.c.created_at,
        ).where(_links.c.deleted_at.is_(None))
    ).all()
    groups: Dict[Tuple[str, str], List[sa.Row]] = defaultdict(list)
    for link in links:
        groups[(str(link.provider_id), str(link.extension_id))].append(link)
    has_abilities = sa.inspect(bind).has_table(ABILITIES_TABLE)
    stats = {"removed": 0, "repointed": 0, "twice": 0}
    kept_ids: List[str] = []
    for group in groups.values():
        if len(group) < 2:
            continue
        kept, *extra = sorted(group, key=_created_key)
        kept_ids.append(str(kept.id))
        extra_ids = [str(link.id) for link in extra]
        for chunk in _chunks(extra_ids):
            if has_abilities:
                stats["repointed"] += bind.execute(
                    _abilities.update()
                    .where(_abilities.c.provider_extension_id.in_(chunk))
                    .values(provider_extension_id=str(kept.id))
                ).rowcount
            bind.execute(_links.delete().where(_links.c.id.in_(chunk)))
        stats["removed"] += len(extra_ids)
    if has_abilities and kept_ids:
        for chunk in _chunks(kept_ids):
            counts = bind.execute(
                sa.select(sa.func.count())
                .select_from(_abilities)
                .where(
                    _abilities.c.provider_extension_id.in_(chunk),
                    _abilities.c.deleted_at.is_(None),
                )
                .group_by(_abilities.c.provider_extension_id, _abilities.c.ability_id)
            ).scalars()
            stats["twice"] += sum(count - 1 for count in counts if count > 1)
    if stats["removed"]:
        logger.warning(
            "provider_extensions: %d duplicate link(s) deleted, %d ability "
            "link(s) moved to the kept link, %d ability link(s) now repeating "
            "another (left in place)",
            stats["removed"],
            stats["repointed"],
            stats["twice"],
        )
    return stats


def upgrade() -> None:
    bind = op.get_bind()
    if not sa.inspect(bind).has_table(LINKS_TABLE):
        return
    dedupe(bind)
    op.create_index(
        INDEX_NAME,
        LINKS_TABLE,
        ["provider_id", "extension_id"],
        unique=True,
        sqlite_where=sa.text(LIVE_ROWS),
        postgresql_where=sa.text(LIVE_ROWS),
    )


def downgrade() -> None:
    """Drops the index only: the duplicates the upgrade deleted are gone
    for good and are not restored."""
    if sa.inspect(op.get_bind()).has_table(LINKS_TABLE):
        op.drop_index(INDEX_NAME, table_name=LINKS_TABLE)
