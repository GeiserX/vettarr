"""Keep consecutive failed checks with the delivery across restarts."""

from alembic import op

revision = "0007_delivery_checks"
down_revision = "0006_retries_and_named_title"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE downloads
            ADD COLUMN IF NOT EXISTS unanswered_checks INTEGER,
            ADD COLUMN IF NOT EXISTS missing_checks INTEGER
        """
    )


def downgrade() -> None:
    op.execute(
        """
        ALTER TABLE downloads
            DROP COLUMN IF EXISTS missing_checks,
            DROP COLUMN IF EXISTS unanswered_checks
        """
    )
