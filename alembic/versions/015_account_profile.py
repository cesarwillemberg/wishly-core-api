"""Account profile, address, e-mail confirmation codes and password resets.

Existing accounts count as confirmed: `email_verified_at` takes their `created_at`, so nobody who
could sign in before is locked out. Their new profile columns stay empty until they fill them in.

The CPF is never stored in the clear: `cpf_cipher` holds it encrypted (AES-GCM, `app/pii.py`) and
`cpf_lookup` an HMAC of it, unique across accounts.

Revision ID: 015_account_profile
Revises: 014_price_alert_emails
Create Date: 2026-12-03
"""

import sqlalchemy as sa
from alembic import op

revision = "015_account_profile"
down_revision = "014_price_alert_emails"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("users") as batch:
        batch.add_column(sa.Column("full_name", sa.Text(), nullable=True))
        batch.add_column(sa.Column("birth_date", sa.Text(), nullable=True))
        batch.add_column(sa.Column("gender", sa.Text(), nullable=True))
        batch.add_column(sa.Column("cpf_cipher", sa.Text(), nullable=True))
        batch.add_column(sa.Column("cpf_lookup", sa.Text(), nullable=True))
        batch.add_column(sa.Column("email_verified_at", sa.Text(), nullable=True))
        batch.add_column(sa.Column("terms_version", sa.Text(), nullable=True))
        batch.add_column(sa.Column("terms_accepted_at", sa.Text(), nullable=True))
        batch.add_column(sa.Column("privacy_version", sa.Text(), nullable=True))
        batch.add_column(sa.Column("privacy_accepted_at", sa.Text(), nullable=True))
        batch.add_column(sa.Column("updated_at", sa.Text(), nullable=True))
    op.execute("UPDATE users SET email_verified_at = created_at WHERE email_verified_at IS NULL")
    op.create_index(
        "uq_users_cpf_lookup",
        "users",
        ["cpf_lookup"],
        unique=True,
        sqlite_where=sa.text("cpf_lookup IS NOT NULL"),
        postgresql_where=sa.text("cpf_lookup IS NOT NULL"),
    )

    op.create_table(
        "user_addresses",
        sa.Column("user_id", sa.Text(), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("country", sa.Text(), nullable=False),
        sa.Column("postal_code", sa.Text(), nullable=True),
        sa.Column("state", sa.Text(), nullable=True),
        sa.Column("city", sa.Text(), nullable=False),
        sa.Column("district", sa.Text(), nullable=True),
        sa.Column("street", sa.Text(), nullable=False),
        sa.Column("number", sa.Text(), nullable=False),
        sa.Column("complement", sa.Text(), nullable=True),
        sa.Column("updated_at", sa.Text(), nullable=False),
    )

    op.create_table(
        "email_codes",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("user_id", sa.Text(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("purpose", sa.Text(), nullable=False),
        sa.Column("email", sa.Text(), nullable=False),
        sa.Column("code_digest", sa.Text(), nullable=False),
        sa.Column("expires_at", sa.Text(), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("consumed_at", sa.Text(), nullable=True),
        sa.Column("created_at", sa.Text(), nullable=False),
        sa.CheckConstraint("purpose IN ('signup', 'email_change')", name="ck_email_codes_purpose"),
    )
    op.create_index("ix_email_codes_user_purpose", "email_codes", ["user_id", "purpose", "created_at"])

    op.create_table(
        "password_resets",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("user_id", sa.Text(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("token_digest", sa.Text(), nullable=False),
        sa.Column("expires_at", sa.Text(), nullable=False),
        sa.Column("used_at", sa.Text(), nullable=True),
        sa.Column("created_at", sa.Text(), nullable=False),
    )
    op.create_index("uq_password_resets_token_digest", "password_resets", ["token_digest"], unique=True)
    op.create_index("ix_password_resets_user", "password_resets", ["user_id", "created_at"])


def downgrade() -> None:
    op.drop_index("ix_password_resets_user", table_name="password_resets")
    op.drop_index("uq_password_resets_token_digest", table_name="password_resets")
    op.drop_table("password_resets")
    op.drop_index("ix_email_codes_user_purpose", table_name="email_codes")
    op.drop_table("email_codes")
    op.drop_table("user_addresses")
    op.drop_index("uq_users_cpf_lookup", table_name="users")
    with op.batch_alter_table("users") as batch:
        for column in (
            "updated_at",
            "privacy_accepted_at",
            "privacy_version",
            "terms_accepted_at",
            "terms_version",
            "email_verified_at",
            "cpf_lookup",
            "cpf_cipher",
            "gender",
            "birth_date",
            "full_name",
        ):
            batch.drop_column(column)
