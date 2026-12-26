"""Keep source versions bound to encrypted owner corrections."""

from alembic import op

revision = "0010"
down_revision = "0009"


def upgrade() -> None:
    op.execute("""
        CREATE TABLE crm.correction_sources (
            correction_id uuid NOT NULL REFERENCES crm.corrections ON DELETE CASCADE,
            message_id uuid NOT NULL,
            edited_at timestamptz,
            quote_author_key text,
            quote_ts_ms bigint,
            PRIMARY KEY (correction_id, message_id)
        )
    """)
    op.execute("""
        CREATE TABLE crm.item_classification_sources (
            item_id uuid NOT NULL REFERENCES crm.items ON DELETE CASCADE,
            message_id uuid NOT NULL,
            edited_at timestamptz,
            quote_author_key text,
            quote_ts_ms bigint,
            PRIMARY KEY (item_id, message_id)
        )
    """)
    op.execute("CREATE INDEX correction_sources_message ON crm.correction_sources (message_id)")


def downgrade() -> None:
    raise RuntimeError("Revision 0010 needs a forward fix to preserve correction provenance")
