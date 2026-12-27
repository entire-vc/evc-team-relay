"""Track SMTP acceptance for Billing renewal notices."""

import sqlalchemy as sa
from alembic import op

revision = "202612260001"
down_revision = "202612250001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "billing_webhook_events", sa.Column("renewal_notice_email_id", sa.Uuid(), nullable=True)
    )
    op.add_column(
        "billing_webhook_events",
        sa.Column("renewal_notice_sent_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("billing_webhook_events", "renewal_notice_sent_at")
    op.drop_column("billing_webhook_events", "renewal_notice_email_id")
