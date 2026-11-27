"""Persist individual email invitations.

Revision ID: 010_email_invites
Revises: 009_profile
Create Date: 2026-11-27
"""

import sqlalchemy as sa
from alembic import op

revision = "010_email_invites"
down_revision = "009_profile"
branch_labels = None
depends_on = None


_ACTIVE_STATUSES = "'pending', 'failed'"


def upgrade() -> None:
    op.create_table(
        "email_invites",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("list_id", sa.Text(), sa.ForeignKey("lists.id", ondelete="CASCADE"), nullable=False),
        sa.Column("email", sa.Text(), nullable=False),
        sa.Column("role", sa.Text(), nullable=False),
        sa.Column("token_digest", sa.Text(), nullable=False),
        sa.Column("expires_at", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False, server_default="pending"),
        sa.Column("created_at", sa.Text(), nullable=False),
        sa.Column("updated_at", sa.Text(), nullable=False),
        sa.Column(
            "accepted_by",
            sa.Text(),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("accepted_at", sa.Text(), nullable=True),
        sa.CheckConstraint("role IN ('editor', 'viewer')", name="ck_email_invites_role"),
        sa.CheckConstraint(
            "status IN ('pending', 'failed', 'accepted', 'cancelled', 'expired')",
            name="ck_email_invites_status",
        ),
    )
    op.create_index("uq_email_invites_token_digest", "email_invites", ["token_digest"], unique=True)
    op.create_index(
        "uq_email_invites_list_email_active",
        "email_invites",
        ["list_id", "email"],
        unique=True,
        sqlite_where=sa.text(f"status IN ({_ACTIVE_STATUSES})"),
        postgresql_where=sa.text(f"status IN ({_ACTIVE_STATUSES})"),
    )


def downgrade() -> None:
    op.drop_index("uq_email_invites_list_email_active", table_name="email_invites")
    op.drop_index("uq_email_invites_token_digest", table_name="email_invites")
    op.drop_table("email_invites")
