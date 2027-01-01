"""Extend signup attribution and store the account survey answer."""

import sqlalchemy as sa
from alembic import op

revision = "202612300002"
down_revision = "202612300001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("users", sa.Column("utm_source", sa.String(64), nullable=True))
    op.add_column("users", sa.Column("utm_medium", sa.String(64), nullable=True))
    op.add_column("users", sa.Column("invited_by_share_id", sa.Uuid(), nullable=True))
    op.add_column("users", sa.Column("signup_invite_id", sa.Uuid(), nullable=True))
    op.add_column("users", sa.Column("sra_answer", sa.String(32), nullable=True))
    op.create_table(
        "oauth_signup_states",
        sa.Column("state_hash", sa.String(64), primary_key=True),
        sa.Column("provider_name", sa.String(50), nullable=False),
        sa.Column("payload", sa.Text(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_oauth_signup_states_expires_at", "oauth_signup_states", ["expires_at"])


def downgrade() -> None:
    op.drop_table("oauth_signup_states")
    op.drop_column("users", "sra_answer")
    op.drop_column("users", "signup_invite_id")
    op.drop_column("users", "invited_by_share_id")
    op.drop_column("users", "utm_medium")
    op.drop_column("users", "utm_source")
