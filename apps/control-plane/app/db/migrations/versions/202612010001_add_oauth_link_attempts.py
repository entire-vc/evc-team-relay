"""Expand-only: session-bound, single-use OIDC account linking."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "202612010001"
down_revision = "202611260001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "user_oauth_accounts",
        sa.Column("profile_sync_allowed", sa.Boolean(), nullable=False, server_default=sa.true()),
    )
    uuid_type = postgresql.UUID(as_uuid=True).with_variant(sa.Uuid(), "sqlite")
    op.create_table(
        "oauth_link_attempts",
        sa.Column("id", uuid_type, primary_key=True),
        sa.Column("state_hash", sa.String(64), nullable=False, unique=True),
        sa.Column(
            "user_id", uuid_type, sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column(
            "provider_id",
            uuid_type,
            sa.ForeignKey("oauth_providers.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("provider_hash", sa.String(64), nullable=False),
        sa.Column("session_hash", sa.String(64), nullable=False),
        sa.Column("nonce", sa.String(64), nullable=False),
        sa.Column("verifier_encrypted", sa.Text(), nullable=True),
        sa.Column("redirect_uri", sa.String(1000), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("consumed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_oauth_link_attempts_expires_at", "oauth_link_attempts", ["expires_at"])


def downgrade() -> None:
    op.drop_table("oauth_link_attempts")
    op.drop_column("user_oauth_accounts", "profile_sync_allowed")
