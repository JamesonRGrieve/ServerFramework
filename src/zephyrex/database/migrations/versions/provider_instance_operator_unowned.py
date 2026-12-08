# SPDX-License-Identifier: AGPL-3.0-or-later
"""provider_instance_operator_unowned

Revision ID: provider_instance_operator_unowned
Revises: provider_extensions_dedup

An operator's provider instance is root- or system-scoped, owned by no user
or team, and created by ROOT or SYSTEM (``BLL_Providers.is_operator_instance``).
ProviderInstanceManager filled in an instance's ``user_id`` with its
requester when none was given, so the instances ROOT or SYSTEM made in an
operator scope through it, and the ``Root_<Provider>`` instances seeded
before ``provider_instance_root_scope``, name ROOT or SYSTEM as their user.

This clears ``user_id`` on every root- or system-scoped instance whose
``user_id`` is ROOT's or SYSTEM's, deleted ones included. Those rows were
the operator's already (ROOT and SYSTEM are the server, not a user), so no
ownership changes meaning; they now read as the rule says. An instance in
an operator scope that names any other user, or a team, is left alone: the
server logs it at boot as one that is not the operator's.

Idempotent: a second run finds no such row. Core SQLAlchemy only, so it
runs alike on SQLite and PostgreSQL.
"""

import logging
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

from zephyrex.lib.Environment import env

revision: str = "provider_instance_operator_unowned"
down_revision: Union[str, None] = "provider_extensions_dedup"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

logger = logging.getLogger(__name__)

INSTANCES_TABLE = "provider_instances"
OPERATOR_SCOPES = ("root", "system")

_instances = sa.table(
    INSTANCES_TABLE,
    sa.column("id", sa.String),
    sa.column("scope", sa.String),
    sa.column("user_id", sa.String),
)


def server_ids() -> Sequence[str]:
    """ROOT's and SYSTEM's ids, as this server knows them."""
    return [found for found in (env("ROOT_ID"), env("SYSTEM_ID")) if found]


def clear_server_users(bind: sa.Connection) -> int:
    """Clear ``user_id`` where an operator-scoped instance names ROOT or
    SYSTEM as its user; the number of instances changed."""
    ids = server_ids()
    if not ids:
        return 0
    cleared = bind.execute(
        _instances.update()
        .where(
            _instances.c.scope.in_(OPERATOR_SCOPES),
            _instances.c.user_id.in_(ids),
        )
        .values(user_id=None)
    ).rowcount
    if cleared:
        logger.warning(
            "provider_instances: %d operator-scoped instance(s) named ROOT or "
            "SYSTEM as their user; user_id cleared",
            cleared,
        )
    return int(cleared or 0)


def upgrade() -> None:
    bind = op.get_bind()
    if not sa.inspect(bind).has_table(INSTANCES_TABLE):
        return
    clear_server_users(bind)


def downgrade() -> None:
    """Nothing to undo: a cleared ``user_id`` named the server, which owns
    an operator-scoped instance either way, and which rows held it is not
    kept. The code before this revision reads such an instance the same
    with or without it."""
