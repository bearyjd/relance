"""Add retractions, reaction removals, and a message writer compatibility check."""

from alembic import op

revision = "0004"
down_revision = "0003"


def upgrade() -> None:
    # ALTER TABLE takes an exclusive lock through commit. Existing inserts
    # finish before this change. Any subsequent insert must name a revision.
    op.execute("ALTER TABLE ingest.messages ADD COLUMN writer_revision smallint NOT NULL DEFAULT 3")
    op.execute("ALTER TABLE ingest.messages ALTER COLUMN writer_revision DROP DEFAULT")
    op.execute("ALTER TABLE ingest.reactions ADD COLUMN removed boolean NOT NULL DEFAULT false")
    op.execute("""
        ALTER TABLE ingest.reactions
          ALTER COLUMN emoji DROP NOT NULL,
          ADD CONSTRAINT reaction_emoji_presence CHECK (removed = (emoji IS NULL))
    """)
    op.execute("ALTER TABLE ingest.tombstones RENAME COLUMN author_key TO author_aci")
    op.execute(
        "CREATE INDEX messages_conv_protocol_time ON ingest.messages (conversation_id, sent_ts_ms)"
    )


def downgrade() -> None:
    raise RuntimeError("Revision 0004 requires a compatible forward fix. See docs/HUMAN_STEPS.md.")
