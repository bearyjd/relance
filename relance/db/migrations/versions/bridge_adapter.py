"""Remember which bridge event became which message, and how far the bridge has read."""

from alembic import op

revision = "0023"
down_revision = "0022"


def upgrade() -> None:
    # Edits and redactions name an earlier event. A row without a message is a redaction that
    # arrived first. Only IDs are kept, and they go with their message or conversation.
    op.execute("""
        CREATE TABLE ingest.bridge_events (
            conversation_id  uuid NOT NULL REFERENCES ingest.conversations ON DELETE CASCADE,
            event_id         text NOT NULL CHECK (char_length(event_id) <= 255),
            message_id       uuid REFERENCES ingest.messages ON DELETE CASCADE,
            PRIMARY KEY (conversation_id, event_id)
        )
    """)
    op.execute("CREATE INDEX bridge_events_message ON ingest.bridge_events (message_id)")
    op.execute("""
        CREATE TABLE ingest.bridge_cursor (
            id     boolean PRIMARY KEY DEFAULT true CHECK (id),
            since  text
        )
    """)
    op.execute("INSERT INTO ingest.bridge_cursor DEFAULT VALUES")


def downgrade() -> None:
    raise RuntimeError("Revision 0023 needs a forward fix to preserve bridged message links")
