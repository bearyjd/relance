"""Record what each item and candidate was extracted from, and which replies lost their quote."""

from alembic import op

revision = "0024"
down_revision = "0023"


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
    op.execute("""
        CREATE TABLE knowledge.candidate_extracted_sources (
            candidate_id uuid NOT NULL REFERENCES knowledge.candidates ON DELETE CASCADE,
            message_id uuid NOT NULL,
            edited_at timestamptz,
            PRIMARY KEY (candidate_id, message_id)
        )
    """)
    # Later merges add citations without changing the summary. Only an origin's author may rewrite
    # or withdraw the item, so an unmarked citation gives nobody that power.
    op.execute("ALTER TABLE crm.item_sources ADD COLUMN origin boolean NOT NULL DEFAULT false")
    # A reply whose quoted message was erased or never stored still points at something else.
    # Without this mark it would look like a reply that quotes nothing.
    op.execute("ALTER TABLE ingest.messages ADD COLUMN quote_lost boolean NOT NULL DEFAULT false")
    op.execute(
        "UPDATE ingest.messages SET quote_lost = true WHERE id IN "
        "(SELECT message_id FROM ingest.events WHERE type = 'message.quote_erased')"
    )


def downgrade() -> None:
    raise RuntimeError("Revision 0024 needs a forward fix to keep closed items from returning")
