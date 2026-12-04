"""Secret Santa: a participant can be tied to a Wishly account (the organizer taking part).

`santa_participants.user_id` lets that person open their own part with their session instead of a
personal token. One account is tied to at most one person per group. Deleting the account only
unties the person.

Revision ID: 017_santa_participant_user
Revises: 016_secret_santa
Create Date: 2026-12-04
"""

import sqlalchemy as sa
from alembic import op

revision = "017_santa_participant_user"
down_revision = "016_secret_santa"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("santa_participants") as batch:
        batch.add_column(sa.Column("user_id", sa.Text(), nullable=True))
        batch.create_foreign_key("fk_santa_participants_user", "users", ["user_id"], ["id"], ondelete="SET NULL")
    op.create_index(
        "uq_santa_participants_user",
        "santa_participants",
        ["group_id", "user_id"],
        unique=True,
        sqlite_where=sa.text("user_id IS NOT NULL"),
        postgresql_where=sa.text("user_id IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("uq_santa_participants_user", table_name="santa_participants")
    with op.batch_alter_table("santa_participants") as batch:
        batch.drop_constraint("fk_santa_participants_user", type_="foreignkey")
        batch.drop_column("user_id")
