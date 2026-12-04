"""Plans: the Wishly Plus subscription on the account, and the Stripe events already handled.

`users` gains the Stripe customer and subscription, the subscription status, `plus_until` (the end
of the paid period plus a grace period), `plus_ended_at` (when Plus last ran out) and
`editable_lists` (a JSON list of the list ids that stay editable after Plus ends).
`billing_events` keeps the id of every Stripe event already applied, so a repeat does nothing.

Revision ID: 018_billing
Revises: 017_santa_participant_user
Create Date: 2026-12-04
"""

import sqlalchemy as sa
from alembic import op

revision = "018_billing"
down_revision = "017_santa_participant_user"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("users") as batch:
        batch.add_column(sa.Column("stripe_customer_id", sa.Text(), nullable=True))
        batch.add_column(sa.Column("stripe_subscription_id", sa.Text(), nullable=True))
        batch.add_column(sa.Column("plus_status", sa.Text(), nullable=True))
        batch.add_column(sa.Column("plus_until", sa.Text(), nullable=True))
        batch.add_column(sa.Column("plus_ended_at", sa.Text(), nullable=True))
        batch.add_column(sa.Column("editable_lists", sa.Text(), nullable=True))
    op.create_index(
        "uq_users_stripe_customer",
        "users",
        ["stripe_customer_id"],
        unique=True,
        sqlite_where=sa.text("stripe_customer_id IS NOT NULL"),
        postgresql_where=sa.text("stripe_customer_id IS NOT NULL"),
    )
    op.create_table(
        "billing_events",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("type", sa.Text(), nullable=False),
        sa.Column("created_at", sa.Text(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("billing_events")
    op.drop_index("uq_users_stripe_customer", table_name="users")
    with op.batch_alter_table("users") as batch:
        batch.drop_column("editable_lists")
        batch.drop_column("plus_ended_at")
        batch.drop_column("plus_until")
        batch.drop_column("plus_status")
        batch.drop_column("stripe_subscription_id")
        batch.drop_column("stripe_customer_id")
