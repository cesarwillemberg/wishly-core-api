"""Outbound clicks: one row per click on a product link, to see which stores the links lead to.

Only the store's domain, where the click came from (`member`, `public` or `santa`) and when. Never
the link, the item, the list or who clicked.

Revision ID: 020_outbound_clicks
Revises: 019_event_passes
Create Date: 2026-12-04
"""

import sqlalchemy as sa
from alembic import op

revision = "020_outbound_clicks"
down_revision = "019_event_passes"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "outbound_clicks",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("domain", sa.Text(), nullable=False),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("affiliate", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.Text(), nullable=False),
    )
    op.create_index("ix_outbound_clicks_created", "outbound_clicks", ["created_at"])


def downgrade() -> None:
    op.drop_index("ix_outbound_clicks_created", table_name="outbound_clicks")
    op.drop_table("outbound_clicks")
