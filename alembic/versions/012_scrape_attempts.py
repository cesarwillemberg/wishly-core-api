"""One row per product page read, for the per-store scrape report.

Only the domain is kept, never the full link. item_id has no foreign key so the
numbers survive when an item is deleted. Old rows are pruned by the API
(WISHLY_SCRAPE_ATTEMPT_DAYS, 90 by default).

Revision ID: 012_scrape_attempts
Revises: 011_subcategories
Create Date: 2026-12-02
"""

import sqlalchemy as sa
from alembic import op

revision = "012_scrape_attempts"
down_revision = "011_subcategories"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "scrape_attempts",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("item_id", sa.Text(), nullable=True),
        sa.Column("domain", sa.Text(), nullable=False),
        sa.Column("trigger", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=True),
        sa.Column("kind", sa.Text(), nullable=True),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("via", sa.Text(), nullable=True),
        sa.Column("http_status", sa.Integer(), nullable=True),
        sa.Column("proxy_used", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("price_found", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("image_found", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("duration_ms", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.Text(), nullable=False),
    )
    op.create_index("ix_scrape_attempts_domain", "scrape_attempts", ["domain", "created_at"])
    op.create_index("ix_scrape_attempts_created", "scrape_attempts", ["created_at"])


def downgrade() -> None:
    op.drop_index("ix_scrape_attempts_created", table_name="scrape_attempts")
    op.drop_index("ix_scrape_attempts_domain", table_name="scrape_attempts")
    op.drop_table("scrape_attempts")
