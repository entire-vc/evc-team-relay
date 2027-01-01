"""Persist verified Billing entitlements and pending SaaS telemetry."""

import sqlalchemy as sa
from alembic import op

revision = "202612300001"
down_revision = "202612290001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "billing_entitlement_snapshots",
        sa.Column(
            "user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
        ),
        sa.Column("service_id", sa.String(100), primary_key=True),
        sa.Column("billing_subscription_id", sa.String(255), nullable=True),
        sa.Column("data", sa.JSON(), nullable=False),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("free_invalidated_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_table(
        "saas_telemetry_outbox",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("event_id", sa.Uuid(), nullable=False),
        sa.Column(
            "user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("scope", sa.String(36), nullable=False),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("arguments", sa.JSON(), nullable=False),
        sa.Column("context", sa.JSON(), nullable=False),
        sa.Column("sync_day", sa.String(10), nullable=True),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("user_id", "sync_day", name="uq_saas_telemetry_outbox_sync_day"),
    )
    op.create_index(
        "ix_saas_telemetry_outbox_user_order", "saas_telemetry_outbox", ["user_id", "id"]
    )
    op.create_index(
        "ix_saas_telemetry_outbox_due", "saas_telemetry_outbox", ["next_attempt_at", "id"]
    )


def downgrade() -> None:
    op.drop_table("saas_telemetry_outbox")
    op.drop_table("billing_entitlement_snapshots")
