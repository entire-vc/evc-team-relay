"""Store the confirmed B2B application on the billing webhook dedup record."""

import sqlalchemy as sa
from alembic import op

revision = "202612180001"
down_revision = "202612010001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "billing_webhook_events",
        sa.Column("b2b_application", sa.JSON(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("billing_webhook_events", "b2b_application")
