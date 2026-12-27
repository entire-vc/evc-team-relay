"""Distinguish queued renewal notices from legacy webhook acknowledgements."""

import sqlalchemy as sa
from alembic import op

revision = "202612250001"
down_revision = "202612180001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "billing_webhook_events",
        sa.Column("renewal_notice_queued", sa.Boolean(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("billing_webhook_events", "renewal_notice_queued")
