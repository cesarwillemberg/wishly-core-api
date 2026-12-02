"""Nested categories: a category may sit inside another one of the same list.

Existing categories stay at the root. The parent is checked by the API (same
list, no cycles, at most five levels) instead of a self-referencing foreign key,
which SQLite cannot add to an existing table.

Revision ID: 011_subcategories
Revises: 010_email_invites
Create Date: 2026-12-01
"""

import sqlalchemy as sa
from alembic import op

revision = "011_subcategories"
down_revision = "010_email_invites"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("categories", sa.Column("parent_id", sa.Text(), nullable=True))
    op.create_index("ix_categories_parent", "categories", ["parent_id"])


def downgrade() -> None:
    op.drop_index("ix_categories_parent", table_name="categories")
    op.drop_column("categories", "parent_id")
