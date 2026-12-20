"""Retain the latest reaction removal so delayed deliveries cannot restore it."""

from alembic import op

revision = "0002"
down_revision = "0001"


def upgrade() -> None:
    op.execute("ALTER TABLE ingest.reactions ADD COLUMN removed boolean NOT NULL DEFAULT false")
    op.execute("ALTER TABLE ingest.tombstones RENAME COLUMN author_key TO author_aci")
    op.execute(
        "CREATE INDEX messages_conv_protocol_time ON ingest.messages (conversation_id, sent_ts_ms)"
    )


def downgrade() -> None:
    raise RuntimeError("Restore the pre-upgrade backup to revert this schema")
