"""When a delivery is tried again, and the title a request named.

Revision ID: 0006_retries_and_named_title
Revises: 0005_delivery_targets
Create Date: 2026-12-25

Nullable columns only:

  * media_items.retry_count: how many times the current hand-over was tried
    without an answer that settles it. NULL when nothing is being retried.
  * media_items.retry_after: when the next try is due. NULL when none is.
  * media_items.named_tmdb_id: the TMDB id the request itself named (a link),
    or a person chose. NULL when the title was found by searching.
  * content_checks.tmdb_original_title: the title in the work's own language,
    for telling whether a release is the title that was checked.

They are kept in the database so a restart neither forgets a retry nor starts
its count again. An older image never names them, so it still runs on the
migrated database and its inserts leave them NULL.

Additive only, and guarded so a second run is a no-op. No row is read,
rewritten or deleted.
"""

from __future__ import annotations

from alembic import op

revision = "0006_retries_and_named_title"
down_revision = "0005_delivery_targets"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE media_items
            ADD COLUMN IF NOT EXISTS retry_count INTEGER,
            ADD COLUMN IF NOT EXISTS retry_after TIMESTAMPTZ,
            ADD COLUMN IF NOT EXISTS named_tmdb_id INTEGER
        """
    )
    op.execute("ALTER TABLE content_checks ADD COLUMN IF NOT EXISTS tmdb_original_title TEXT")


def downgrade() -> None:
    op.execute("ALTER TABLE content_checks DROP COLUMN IF EXISTS tmdb_original_title")
    op.execute(
        """
        ALTER TABLE media_items
            DROP COLUMN IF EXISTS named_tmdb_id,
            DROP COLUMN IF EXISTS retry_after,
            DROP COLUMN IF EXISTS retry_count
        """
    )
