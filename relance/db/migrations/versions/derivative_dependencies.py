"""Keep input privacy dependencies separately from model citations."""

from alembic import op

revision = "0008"
down_revision = "0007"


def upgrade() -> None:
    op.execute("""
        CREATE TABLE crm.item_dependencies (
            item_id uuid NOT NULL REFERENCES crm.items ON DELETE CASCADE,
            message_id uuid NOT NULL,
            PRIMARY KEY (item_id, message_id)
        )
    """)
    op.execute("CREATE INDEX item_dependencies_message ON crm.item_dependencies (message_id)")
    op.execute("""
        CREATE VIEW crm.item_source_privacy AS
        SELECT item_id, message_id FROM crm.item_sources
        UNION
        SELECT item_id, message_id FROM crm.item_dependencies
    """)
    op.execute("""
        CREATE TABLE knowledge.candidate_dependencies (
            candidate_id uuid NOT NULL REFERENCES knowledge.candidates ON DELETE CASCADE,
            message_id uuid NOT NULL,
            PRIMARY KEY (candidate_id, message_id)
        )
    """)
    op.execute(
        "CREATE INDEX candidate_dependencies_message "
        "ON knowledge.candidate_dependencies (message_id)"
    )
    op.execute("""
        CREATE VIEW knowledge.candidate_source_privacy AS
        SELECT candidate_id, message_id FROM knowledge.candidate_sources
        UNION
        SELECT candidate_id, message_id FROM knowledge.candidate_dependencies
    """)


def downgrade() -> None:
    raise RuntimeError("Revision 0008 needs a forward fix to preserve source erasure dependencies")
