# SPDX-License-Identifier: AGPL-3.0-or-later
"""Initial migration for gatherings: the ``gatherings``,
``gathering_invitations``, ``gathering_proposals`` and
``gathering_bookings`` tables."""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "001_gatherings_initial"
down_revision: Union[str, None] = None
branch_labels: Union[str, Sequence[str], None] = ("ext_gatherings",)
depends_on: Union[str, Sequence[str], None] = None

TABLE_INFO = {"extension": "gatherings"}


def _text(name: str, comment: str, nullable: bool = False) -> sa.Column:
    return sa.Column(name, sa.String(), nullable=nullable, comment=comment)


def _time(name: str, comment: str, nullable: bool = False) -> sa.Column:
    return sa.Column(name, sa.DateTime(), nullable=nullable, comment=comment)


def _record_columns() -> list:
    return [
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("created_by_user_id", sa.String(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.Column("updated_by_user_id", sa.String(), nullable=True),
        sa.Column("deleted_by_user_id", sa.String(), nullable=True),
        sa.Column("deleted_at", sa.DateTime(), nullable=True),
    ]


def _create(name: str, comment: str, indexed: tuple, *columns: sa.Column) -> None:
    if sa.inspect(op.get_bind()).has_table(name):
        return
    op.create_table(
        name,
        *columns,
        *_record_columns(),
        sa.PrimaryKeyConstraint("id"),
        comment=comment,
        info=TABLE_INFO,
    )
    for column in ("created_by_user_id", *indexed):
        op.create_index(f"ix_{name}_{column}", name, [column])


def _once_a_person(name: str) -> None:
    """One live row a person in each gathering."""
    index = f"uq_{name}_live"
    if index in {i["name"] for i in sa.inspect(op.get_bind()).get_indexes(name)}:
        return
    op.create_index(
        index,
        name,
        ["gathering_id", "user_id"],
        unique=True,
        sqlite_where=sa.text("deleted_at IS NULL"),
        postgresql_where=sa.text("deleted_at IS NULL"),
        mssql_where=sa.text("deleted_at IS NULL"),
    )


def upgrade() -> None:
    _create(
        "gatherings",
        "Events a host invites people to",
        (),
        _text("title", "What it is called"),
        _text("place", "Where it is", nullable=True),
        _text("details", "Anything else the guests should know", nullable=True),
        _time("starts_at", "When it starts (UTC)"),
        _time("ends_at", "When it ends (UTC)"),
        sa.Column(
            "capacity",
            sa.Integer(),
            nullable=True,
            comment="How many guests there is room for; none for any number",
        ),
        sa.Column(
            "guests_see_each_other",
            sa.Boolean(),
            nullable=False,
            comment="Whether guests see who else is invited and their answers",
        ),
        _time("cancelled_at", "When the host called it off", nullable=True),
    )
    _create(
        "gathering_invitations",
        "Who is invited to each gathering, and their answer",
        ("gathering_id", "user_id"),
        _text("gathering_id", "The gathering"),
        _text("user_id", "The account invited"),
        _text("answer", "invited, yes, no or maybe"),
        _text("note", "What they told the host with their answer", nullable=True),
        _time("answered_at", "When they last answered", nullable=True),
        _time("place_since", "Since when they have held a place in line", True),
    )
    _create(
        "gathering_proposals",
        "Other times the guests of a gathering propose",
        ("gathering_id", "user_id"),
        _text("gathering_id", "The gathering"),
        _text("user_id", "The guest who proposed it"),
        _time("starts_at", "When it would start (UTC)"),
        _time("ends_at", "When it would end (UTC)"),
        _text("note", "What they told the host with it", nullable=True),
        _text("status", "pending, accepted or declined"),
    )
    _create(
        "gathering_bookings",
        "The calendar events made for each gathering",
        ("gathering_id", "user_id"),
        _text("gathering_id", "The gathering"),
        _text("user_id", "Whose calendar it is in"),
        _text("booked_by", "Who put it there"),
        _text("account_id", "Which of their calendar accounts"),
        _text("event_id", "The event there; none while being made", nullable=True),
    )
    _once_a_person("gathering_invitations")
    _once_a_person("gathering_bookings")


def downgrade() -> None:
    for name in (
        "gathering_bookings",
        "gathering_proposals",
        "gathering_invitations",
        "gatherings",
    ):
        op.drop_table(name)
