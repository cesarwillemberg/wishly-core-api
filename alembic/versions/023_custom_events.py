"""Custom events: chá de bebê, aniversário, vaquinha, ajuda, doação and outro.

`event_pages` is the public page every custom kind shares (slug, draft/published, place, text, the
linked Wishly list, the Pix key and the organizer's switches). Each kind with fields of its own has
a table keyed by the event id; "outro" has none (its name is `events.custom_label`). `event_guests`
holds who answered, with their answer and message; a guest without an account is known by the
SHA-256 digest of a personal token. Every row goes with its event (cascade).

`notifications.event_id` lets the bell point at an event. It has no foreign key, like `item_id`,
because SQLite cannot add one to an existing table.

Revision ID: 023_custom_events
Revises: 022_plus_pix_years
Create Date: 2026-12-05
"""

import sqlalchemy as sa
from alembic import op

revision = "023_custom_events"
down_revision = "022_plus_pix_years"
branch_labels = None
depends_on = None


def _event_id() -> sa.Column:
    return sa.Column("id", sa.Text(), sa.ForeignKey("events.id", ondelete="CASCADE"), primary_key=True)


def upgrade() -> None:
    op.create_table(
        "event_pages",
        _event_id(),
        sa.Column("slug", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False, server_default="draft"),
        sa.Column("published_at", sa.Text(), nullable=True),
        sa.Column("closed_at", sa.Text(), nullable=True),
        sa.Column("location", sa.Text(), nullable=True),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("list_id", sa.Text(), sa.ForeignKey("lists.id", ondelete="SET NULL"), nullable=True),
        sa.Column("show_guests", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("show_messages", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("email_digest", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("digest_sent_at", sa.Text(), nullable=True),
        sa.Column("pix_key", sa.Text(), nullable=True),
        sa.Column("pix_name", sa.Text(), nullable=True),
        sa.Column("pix_city", sa.Text(), nullable=True),
        sa.Column("updated_at", sa.Text(), nullable=False),
        sa.CheckConstraint("status IN ('draft', 'published')", name="ck_event_pages_status"),
    )
    op.create_index("uq_event_pages_slug", "event_pages", ["slug"], unique=True)
    op.create_index("ix_event_pages_list", "event_pages", ["list_id"])

    op.create_table(
        "baby_shower_events",
        _event_id(),
        sa.Column("baby_name", sa.Text(), nullable=True),
        sa.Column("baby_sex", sa.Text(), nullable=True),
    )
    op.create_table(
        "birthday_events",
        _event_id(),
        sa.Column("person_name", sa.Text(), nullable=False),
        sa.Column("turning_age", sa.Integer(), nullable=True),
    )
    op.create_table(
        "fundraiser_events",
        _event_id(),
        sa.Column("goal_text", sa.Text(), nullable=False),
        sa.Column("goal_cents", sa.Integer(), nullable=False),
        sa.Column("raised_cents", sa.Integer(), nullable=False, server_default="0"),
    )
    op.create_table(
        "help_events",
        _event_id(),
        sa.Column("beneficiary", sa.Text(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("goal_cents", sa.Integer(), nullable=True),
        sa.Column("raised_cents", sa.Integer(), nullable=False, server_default="0"),
    )
    op.create_table(
        "donation_events",
        _event_id(),
        sa.Column("cause", sa.Text(), nullable=False),
        sa.Column("drop_off", sa.Text(), nullable=True),
        sa.Column("goal_cents", sa.Integer(), nullable=True),
        sa.Column("raised_cents", sa.Integer(), nullable=False, server_default="0"),
    )

    op.create_table(
        "event_guests",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("event_id", sa.Text(), sa.ForeignKey("events.id", ondelete="CASCADE"), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("name_key", sa.Text(), nullable=False),
        sa.Column("answer", sa.Text(), nullable=False),
        sa.Column("message", sa.Text(), nullable=True),
        sa.Column("message_at", sa.Text(), nullable=True),
        sa.Column("token_hash", sa.Text(), nullable=True),
        sa.Column("user_id", sa.Text(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("created_at", sa.Text(), nullable=False),
        sa.Column("updated_at", sa.Text(), nullable=False),
        sa.CheckConstraint("answer IN ('going', 'maybe', 'not_going')", name="ck_event_guests_answer"),
    )
    op.create_index("ix_event_guests_event", "event_guests", ["event_id", "created_at"])
    op.create_index("uq_event_guests_name", "event_guests", ["event_id", "name_key"], unique=True)
    op.create_index(
        "uq_event_guests_token",
        "event_guests",
        ["token_hash"],
        unique=True,
        sqlite_where=sa.text("token_hash IS NOT NULL"),
        postgresql_where=sa.text("token_hash IS NOT NULL"),
    )
    op.create_index(
        "uq_event_guests_user",
        "event_guests",
        ["event_id", "user_id"],
        unique=True,
        sqlite_where=sa.text("user_id IS NOT NULL"),
        postgresql_where=sa.text("user_id IS NOT NULL"),
    )
    op.create_index("ix_event_guests_user", "event_guests", ["user_id"])

    op.add_column("notifications", sa.Column("event_id", sa.Text(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("notifications") as batch:
        batch.drop_column("event_id")
    op.drop_index("ix_event_guests_user", table_name="event_guests")
    op.drop_index("uq_event_guests_user", table_name="event_guests")
    op.drop_index("uq_event_guests_token", table_name="event_guests")
    op.drop_index("uq_event_guests_name", table_name="event_guests")
    op.drop_index("ix_event_guests_event", table_name="event_guests")
    op.drop_table("event_guests")
    for table in ("donation_events", "help_events", "fundraiser_events", "birthday_events", "baby_shower_events"):
        op.drop_table(table)
    op.drop_index("ix_event_pages_list", table_name="event_pages")
    op.drop_index("uq_event_pages_slug", table_name="event_pages")
    op.drop_table("event_pages")
    # The previous API knows only secret Santa; custom events would be rows without a page.
    op.execute(
        "DELETE FROM events WHERE kind IN ('cha_de_bebe', 'aniversario', 'vaquinha', 'ajuda', 'doacao', 'outro')"
    )
