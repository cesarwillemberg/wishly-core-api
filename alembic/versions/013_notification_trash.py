"""Notification trash: a deleted notification keeps its row until it is removed for good.

`deleted_at` is NULL for a notification that is shown and holds the time it was moved to the trash
otherwise. Restoring clears it; deleting permanently removes the row.

Revision ID: 013_notification_trash
Revises: 012_scrape_attempts
Create Date: 2026-12-03
"""

import sqlalchemy as sa
from alembic import op

revision = "013_notification_trash"
down_revision = "012_scrape_attempts"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("notifications", sa.Column("deleted_at", sa.Text(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("notifications") as batch:
        batch.drop_column("deleted_at")
