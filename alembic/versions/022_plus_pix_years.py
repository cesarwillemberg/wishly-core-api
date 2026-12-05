"""Pix years: Wishly Plus paid once by Pix for 12 months, outside any Stripe subscription.

One row per paid Checkout session (`stripe_session_id` is unique, so a repeated event adds nothing).
A new year starts at the later of the payment and the current Pix end, so years add up. The account's
Pix end is the latest `expires_at`; `save_subscription` keeps it when a subscription ends earlier.
`reminded_at` marks the one e-mail sent before the year runs out.

Revision ID: 022_plus_pix_years
Revises: 021_events
Create Date: 2026-12-05
"""

import sqlalchemy as sa
from alembic import op

revision = "022_plus_pix_years"
down_revision = "021_events"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "plus_pix_years",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("user_id", sa.Text(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("stripe_session_id", sa.Text(), nullable=False, unique=True),
        sa.Column("starts_at", sa.Text(), nullable=False),
        sa.Column("expires_at", sa.Text(), nullable=False),
        sa.Column("created_at", sa.Text(), nullable=False),
        sa.Column("reminded_at", sa.Text(), nullable=True),
    )
    op.create_index("ix_plus_pix_years_user", "plus_pix_years", ["user_id", "expires_at"])
    op.create_index("ix_plus_pix_years_expires", "plus_pix_years", ["expires_at"])


def downgrade() -> None:
    op.drop_index("ix_plus_pix_years_expires", table_name="plus_pix_years")
    op.drop_index("ix_plus_pix_years_user", table_name="plus_pix_years")
    op.drop_table("plus_pix_years")
