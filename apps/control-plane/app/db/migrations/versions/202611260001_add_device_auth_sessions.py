"""add device_auth_sessions for RFC 8628 Device Authorization Flow

Expand-only: creates a new table for browser-based device connect sessions.
Old code ignores it.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "202611260001"
down_revision = "202611180001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "device_auth_sessions",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True).with_variant(sa.Uuid(), "sqlite"),
            primary_key=True,
        ),
        sa.Column("device_code_hash", sa.String(length=64), nullable=False),
        sa.Column("user_code", sa.String(length=16), nullable=False),
        sa.Column("client_name", sa.String(length=128), nullable=False),
        sa.Column("device_label", sa.String(length=255), nullable=True),
        sa.Column("created_ip", sa.String(length=64), nullable=True),
        sa.Column("requested_scopes", sa.String(length=255), nullable=True),
        sa.Column("status", sa.String(length=32), nullable=False, server_default="pending"),
        sa.Column(
            "user_id",
            postgresql.UUID(as_uuid=True).with_variant(sa.Uuid(), "sqlite"),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=True,
        ),
        sa.Column("approved_payload_encrypted", sa.Text(), nullable=True),
        sa.Column("issued_key_ids", sa.Text(), nullable=True),
        sa.Column("interval_seconds", sa.Integer(), nullable=False, server_default="5"),
        sa.Column("last_polled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("consumed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
    )
    op.create_index(
        "ix_device_auth_sessions_device_code_hash",
        "device_auth_sessions",
        ["device_code_hash"],
        unique=True,
    )
    op.create_index(
        "ix_device_auth_sessions_user_code",
        "device_auth_sessions",
        ["user_code"],
        unique=True,
    )
    op.create_index(
        "ix_device_auth_sessions_user_id",
        "device_auth_sessions",
        ["user_id"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_device_auth_sessions_user_id", table_name="device_auth_sessions")
    op.drop_index("ix_device_auth_sessions_user_code", table_name="device_auth_sessions")
    op.drop_index("ix_device_auth_sessions_device_code_hash", table_name="device_auth_sessions")
    op.drop_table("device_auth_sessions")
