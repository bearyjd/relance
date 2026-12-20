"""Retain the latest reaction removal so delayed deliveries cannot restore it."""

from alembic import op

revision = "0002"
down_revision = "0001"


def upgrade() -> None:
    op.execute("ALTER TABLE ingest.reactions ADD COLUMN removed boolean NOT NULL DEFAULT false")


def downgrade() -> None:
    raise RuntimeError("Restore the pre-upgrade backup to revert this schema")
