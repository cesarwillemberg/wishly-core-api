"""Event passes: a one-off payment that takes one list or one secret Santa group out of the limits.

One row per paid Checkout session (`stripe_session_id` is unique, so a repeated event adds nothing).
`kind` is `list` or `santa`; `target_id` is the list or the group, kept without a foreign key so a
deleted target leaves the payment record. A list pass lasts 12 months; a group pass, until the
group's own `delete_after`.

Revision ID: 019_event_passes
Revises: 018_billing
Create Date: 2026-12-04
"""

import sqlalchemy as sa
from alembic import op

revision = "019_event_passes"
down_revision = "018_billing"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "event_passes",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("user_id", sa.Text(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("target_id", sa.Text(), nullable=False),
        sa.Column("stripe_session_id", sa.Text(), nullable=False, unique=True),
        sa.Column("created_at", sa.Text(), nullable=False),
        sa.Column("expires_at", sa.Text(), nullable=False),
    )
    op.create_index("ix_event_passes_target", "event_passes", ["kind", "target_id"])
    op.create_index("ix_event_passes_user", "event_passes", ["user_id"])


def downgrade() -> None:
    op.drop_index("ix_event_passes_user", table_name="event_passes")
    op.drop_index("ix_event_passes_target", table_name="event_passes")
    op.drop_table("event_passes")
