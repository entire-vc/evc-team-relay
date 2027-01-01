"""Store signup attribution and SaaS telemetry milestones."""

import sqlalchemy as sa
from alembic import op

revision = "202612290001"
down_revision = "202612270001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("users", sa.Column("utm_campaign", sa.String(64), nullable=True))
    op.create_table(
        "saas_telemetry_state",
        sa.Column(
            "user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
        ),
        sa.Column("scope", sa.String(36), primary_key=True),
        sa.Column("data", sa.JSON(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("saas_telemetry_state")
    op.drop_column("users", "utm_campaign")
