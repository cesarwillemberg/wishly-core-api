"""Events: one table for what every kind of event shares (kind, owner, title, date, retention).

A secret Santa group is the first kind: `santa_groups.id` now references `events.id` with cascade,
and the shared columns (`owner_id`, `name`, `event_at`, `delete_after`, `created_at`) move to
`events` (`owner_id`, `title`, `starts_at`, `delete_after`, `created_at`). The draw state stays in
`santa_groups`. `category` and `custom_label` are for the custom events that come later (baby
shower, birthday, collection...); a secret Santa leaves them empty.

There is no CHECK on `kind` or `category`: the API validates them, and a new kind must not need
SQLite to rebuild the table.

On SQLite the batch step rebuilds `santa_groups`. Alembic's connection does not turn on
`foreign_keys`, so dropping the old table does not cascade to participants, wishes or the draw.

Revision ID: 021_events
Revises: 020_outbound_clicks
Create Date: 2026-12-04
"""

import sqlalchemy as sa
from alembic import op

revision = "021_events"
down_revision = "020_outbound_clicks"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "events",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("category", sa.Text(), nullable=True),
        sa.Column("custom_label", sa.Text(), nullable=True),
        sa.Column("owner_id", sa.Text(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("starts_at", sa.Text(), nullable=True),
        sa.Column("delete_after", sa.Text(), nullable=False),
        sa.Column("created_at", sa.Text(), nullable=False),
        sa.Column("updated_at", sa.Text(), nullable=False),
    )
    op.create_index("ix_events_owner", "events", ["owner_id", "created_at"])
    op.create_index("ix_events_delete_after", "events", ["delete_after"])
    op.execute(
        """
        INSERT INTO events (
          id, kind, category, custom_label, owner_id, title, starts_at, delete_after, created_at, updated_at
        )
        SELECT id, 'secret_santa', NULL, NULL, owner_id, name, event_at, delete_after, created_at, updated_at
        FROM santa_groups
        """
    )
    # Indexes on the columns that leave, before the batch step tries to rebuild them.
    op.drop_index("ix_santa_groups_owner", table_name="santa_groups")
    op.drop_index("ix_santa_groups_delete_after", table_name="santa_groups")
    with op.batch_alter_table("santa_groups") as batch:
        for column in ("owner_id", "name", "event_at", "delete_after", "created_at"):
            batch.drop_column(column)
        batch.create_foreign_key("fk_santa_groups_event", "events", ["id"], ["id"], ondelete="CASCADE")


def downgrade() -> None:
    with op.batch_alter_table("santa_groups") as batch:
        batch.drop_constraint("fk_santa_groups_event", type_="foreignkey")
        batch.add_column(sa.Column("owner_id", sa.Text(), nullable=True))
        batch.add_column(sa.Column("name", sa.Text(), nullable=True))
        batch.add_column(sa.Column("event_at", sa.Text(), nullable=True))
        batch.add_column(sa.Column("delete_after", sa.Text(), nullable=True))
        batch.add_column(sa.Column("created_at", sa.Text(), nullable=True))
    for column, source in (
        ("owner_id", "owner_id"),
        ("name", "title"),
        ("event_at", "starts_at"),
        ("delete_after", "delete_after"),
        ("created_at", "created_at"),
    ):
        op.execute(
            f"UPDATE santa_groups SET {column} = (SELECT events.{source} FROM events WHERE events.id = santa_groups.id)"
        )
    with op.batch_alter_table("santa_groups") as batch:
        for column in ("owner_id", "name", "delete_after", "created_at"):
            batch.alter_column(column, existing_type=sa.Text(), nullable=False)
        batch.create_foreign_key("fk_santa_groups_owner", "users", ["owner_id"], ["id"], ondelete="CASCADE")
    op.create_index("ix_santa_groups_owner", "santa_groups", ["owner_id", "created_at"])
    op.create_index("ix_santa_groups_delete_after", "santa_groups", ["delete_after"])
    op.drop_index("ix_events_delete_after", table_name="events")
    op.drop_index("ix_events_owner", table_name="events")
    op.drop_table("events")
