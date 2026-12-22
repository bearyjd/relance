"""Record which source revisions were new input to the pass behind each item."""

from alembic import op

revision = "0016"
down_revision = "0015"


def upgrade() -> None:
    # Classification sources also list messages that were only visible as context. Those may
    # still be waiting for their own extraction, so they cannot show that a proposal is a re-run.
    op.execute("""
        CREATE TABLE crm.item_extracted_sources (
            item_id uuid NOT NULL REFERENCES crm.items ON DELETE CASCADE,
            message_id uuid NOT NULL,
            edited_at timestamptz,
            PRIMARY KEY (item_id, message_id)
        )
    """)
    op.execute(
        "CREATE INDEX item_extracted_sources_message ON crm.item_extracted_sources (message_id)"
    )


def downgrade() -> None:
    raise RuntimeError("Revision 0016 needs a forward fix to keep closed items from returning")
