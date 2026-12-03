"""Price-drop e-mails sent: one row per person and item, overwritten on each e-mail.

The API reads it to skip an e-mail about the same item within seven days unless the price fell
another 5% below the one the last e-mail announced. Deleting the person or the item removes the row.

Revision ID: 014_price_alert_emails
Revises: 013_notification_trash
Create Date: 2026-12-03
"""

import sqlalchemy as sa
from alembic import op

revision = "014_price_alert_emails"
down_revision = "013_notification_trash"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "price_alert_emails",
        sa.Column("user_id", sa.Text(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("item_id", sa.Text(), sa.ForeignKey("items.id", ondelete="CASCADE"), nullable=False),
        sa.Column("price", sa.Float(), nullable=False),
        sa.Column("currency", sa.Text(), nullable=True),
        sa.Column("sent_at", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("user_id", "item_id"),
    )
    op.create_index("ix_price_alert_emails_item", "price_alert_emails", ["item_id"])


def downgrade() -> None:
    op.drop_index("ix_price_alert_emails_item", table_name="price_alert_emails")
    op.drop_table("price_alert_emails")
