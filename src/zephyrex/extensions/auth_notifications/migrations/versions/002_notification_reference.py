# SPDX-License-Identifier: AGPL-3.0-or-later
"""user_notifications.notification_id references notifications.id.

The delivery row named its notification by a bare string: nothing held it
to a real notification, so a row could point at none (or at a notification
id guessed from elsewhere). The model now declares it as
``NotificationModel.Reference``; this adds the foreign key.

A delivery row whose notification does not exist names nothing a user can
be shown, and would block the key: such rows are removed first (their
count is logged). Soft-deleted notifications still exist, so rows naming
them stay.

The downgrade drops the key; removed rows are not restored.
"""

import logging
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "002_auth_notifications_notification_reference"
down_revision: Union[str, None] = "001_auth_notifications_initial"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

CONSTRAINT = "fk_user_notifications_notification_id"
log = logging.getLogger("alembic.runtime.migration")

_deliveries = sa.table(
    "user_notifications", sa.column("id", sa.String), sa.column("notification_id")
)
_notifications = sa.table("notifications", sa.column("id", sa.String))


def _has_key(bind: sa.engine.Connection) -> bool:
    return any(
        key.get("referred_table") == "notifications"
        and key.get("constrained_columns") == ["notification_id"]
        for key in sa.inspect(bind).get_foreign_keys("user_notifications")
    )


def upgrade() -> None:
    bind = op.get_bind()
    if _has_key(bind):
        return
    orphaned = sa.delete(_deliveries).where(
        ~sa.exists().where(_notifications.c.id == _deliveries.c.notification_id)
    )
    removed = bind.execute(orphaned).rowcount
    if removed:
        log.warning(
            "auth_notifications: removed %s delivery rows naming no notification",
            removed,
        )
    with op.batch_alter_table("user_notifications") as batch:
        batch.create_foreign_key(
            CONSTRAINT, "notifications", ["notification_id"], ["id"]
        )


def downgrade() -> None:
    with op.batch_alter_table("user_notifications") as batch:
        batch.drop_constraint(CONSTRAINT, type_="foreignkey")
