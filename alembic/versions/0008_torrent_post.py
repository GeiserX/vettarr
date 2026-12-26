"""Remember which torrent deliveries still need to act on their post."""

from alembic import op

revision = "0008_torrent_post"
down_revision = "0007_delivery_checks"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE downloads ADD COLUMN IF NOT EXISTS post_pending BOOLEAN")


def downgrade() -> None:
    op.execute("ALTER TABLE downloads DROP COLUMN IF EXISTS post_pending")
