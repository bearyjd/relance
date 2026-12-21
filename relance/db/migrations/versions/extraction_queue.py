"""Persist the ingest-to-extraction cursor and body-free work queue."""

from alembic import op

revision = "0006"
down_revision = "0005"


def upgrade() -> None:
    op.execute("""
        CREATE TABLE core.extraction_cursor (
            singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
            seq bigint NOT NULL CHECK (seq >= 0)
        )
    """)
    op.execute("INSERT INTO core.extraction_cursor (seq) VALUES (0)")
    op.execute("""
        CREATE TABLE core.extraction_pending (
            message_id uuid PRIMARY KEY,
            conversation_id uuid NOT NULL,
            event_seq bigint NOT NULL UNIQUE CHECK (event_seq > 0),
            queued_at timestamptz NOT NULL DEFAULT now(),
            ready_at timestamptz NOT NULL DEFAULT now(),
            attempts integer NOT NULL DEFAULT 0 CHECK (attempts >= 0)
        )
    """)
    op.execute("""
        CREATE INDEX extraction_pending_conversation_time
            ON core.extraction_pending (conversation_id, ready_at, event_seq)
    """)
    op.execute("""
        CREATE TABLE core.extraction_erased (
            conversation_id uuid NOT NULL,
            message_id uuid NOT NULL,
            event_seq bigint NOT NULL CHECK (event_seq > 0),
            PRIMARY KEY (conversation_id, message_id)
        )
    """)


def downgrade() -> None:
    raise RuntimeError("Revision 0006 needs a forward fix to preserve pending extraction jobs")
