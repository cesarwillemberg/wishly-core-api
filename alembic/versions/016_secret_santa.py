"""Secret Santa groups: participants, exclusions, the current draw and simple wish items.

A group belongs to a Wishly account (the organizer). Participants have no account: they claim a
name and keep a personal token, of which only the SHA-256 digest (`token_hash`) is stored.
`santa_assignments` holds only the current draw (`draw_version`); a new draw replaces it.

`delete_after` is when the group and everything in it must be gone: 60 days after the event, or
120 days after creation without an event date. Reads ignore groups past it; a cron removes them.

Revision ID: 016_secret_santa
Revises: 015_account_profile
Create Date: 2026-12-03
"""

import sqlalchemy as sa
from alembic import op

revision = "016_secret_santa"
down_revision = "015_account_profile"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "santa_groups",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("owner_id", sa.Text(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("slug", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("event_at", sa.Text(), nullable=True),
        sa.Column("budget_min_cents", sa.Integer(), nullable=True),
        sa.Column("budget_max_cents", sa.Integer(), nullable=True),
        sa.Column("allow_self_join", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("avoid_reciprocal", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("status", sa.Text(), nullable=False, server_default="draft"),
        sa.Column("draw_version", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("relaxed", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("drawn_at", sa.Text(), nullable=True),
        sa.Column("delete_after", sa.Text(), nullable=False),
        sa.Column("created_at", sa.Text(), nullable=False),
        sa.Column("updated_at", sa.Text(), nullable=False),
        sa.CheckConstraint("status IN ('draft', 'drawn')", name="ck_santa_groups_status"),
    )
    op.create_index("uq_santa_groups_slug", "santa_groups", ["slug"], unique=True)
    op.create_index("ix_santa_groups_owner", "santa_groups", ["owner_id", "created_at"])
    op.create_index("ix_santa_groups_delete_after", "santa_groups", ["delete_after"])

    op.create_table(
        "santa_participants",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("group_id", sa.Text(), sa.ForeignKey("santa_groups.id", ondelete="CASCADE"), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("name_key", sa.Text(), nullable=False),
        sa.Column("claimed_at", sa.Text(), nullable=True),
        sa.Column("token_hash", sa.Text(), nullable=True),
        sa.Column("email", sa.Text(), nullable=True),
        sa.Column("email_consent_at", sa.Text(), nullable=True),
        sa.Column("wishlist_list_id", sa.Text(), sa.ForeignKey("lists.id", ondelete="SET NULL"), nullable=True),
        sa.Column("first_viewed_at", sa.Text(), nullable=True),
        sa.Column("viewed_version", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.Text(), nullable=False),
    )
    op.create_index("ix_santa_participants_group", "santa_participants", ["group_id", "created_at"])
    op.create_index("uq_santa_participants_name", "santa_participants", ["group_id", "name_key"], unique=True)
    op.create_index(
        "uq_santa_participants_token",
        "santa_participants",
        ["token_hash"],
        unique=True,
        sqlite_where=sa.text("token_hash IS NOT NULL"),
        postgresql_where=sa.text("token_hash IS NOT NULL"),
    )
    op.create_index("ix_santa_participants_list", "santa_participants", ["wishlist_list_id"])

    op.create_table(
        "santa_exclusions",
        sa.Column("group_id", sa.Text(), sa.ForeignKey("santa_groups.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("giver_id", sa.Text(), sa.ForeignKey("santa_participants.id", ondelete="CASCADE"), primary_key=True),
        sa.Column(
            "receiver_id",
            sa.Text(),
            sa.ForeignKey("santa_participants.id", ondelete="CASCADE"),
            primary_key=True,
        ),
    )

    op.create_table(
        "santa_assignments",
        sa.Column("group_id", sa.Text(), sa.ForeignKey("santa_groups.id", ondelete="CASCADE"), nullable=False),
        sa.Column("draw_version", sa.Integer(), nullable=False),
        sa.Column("giver_id", sa.Text(), sa.ForeignKey("santa_participants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("receiver_id", sa.Text(), sa.ForeignKey("santa_participants.id", ondelete="CASCADE"), nullable=False),
    )
    op.create_index(
        "uq_santa_assignments_giver", "santa_assignments", ["group_id", "draw_version", "giver_id"], unique=True
    )
    op.create_index(
        "uq_santa_assignments_receiver",
        "santa_assignments",
        ["group_id", "draw_version", "receiver_id"],
        unique=True,
    )

    op.create_table(
        "santa_wishes",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column(
            "participant_id",
            sa.Text(),
            sa.ForeignKey("santa_participants.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("url", sa.Text(), nullable=True),
        sa.Column("price_cents", sa.Integer(), nullable=True),
        sa.Column("position", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.Text(), nullable=False),
    )
    op.create_index("ix_santa_wishes_participant", "santa_wishes", ["participant_id", "position"])


def downgrade() -> None:
    op.drop_index("ix_santa_wishes_participant", table_name="santa_wishes")
    op.drop_table("santa_wishes")
    op.drop_index("uq_santa_assignments_receiver", table_name="santa_assignments")
    op.drop_index("uq_santa_assignments_giver", table_name="santa_assignments")
    op.drop_table("santa_assignments")
    op.drop_table("santa_exclusions")
    op.drop_index("ix_santa_participants_list", table_name="santa_participants")
    op.drop_index("uq_santa_participants_token", table_name="santa_participants")
    op.drop_index("uq_santa_participants_name", table_name="santa_participants")
    op.drop_index("ix_santa_participants_group", table_name="santa_participants")
    op.drop_table("santa_participants")
    op.drop_index("ix_santa_groups_delete_after", table_name="santa_groups")
    op.drop_index("ix_santa_groups_owner", table_name="santa_groups")
    op.drop_index("uq_santa_groups_slug", table_name="santa_groups")
    op.drop_table("santa_groups")
