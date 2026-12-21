"""Store bounded leases on existing body-free extraction jobs."""

from alembic import op

revision = "0007"
down_revision = "0006"


def upgrade() -> None:
    op.execute("""
        ALTER TABLE core.extraction_pending
            ADD COLUMN lease_id uuid,
            ADD COLUMN lease_until timestamptz,
            ADD COLUMN lease_scope_xid text,
            ADD CONSTRAINT extraction_lease_pair
                CHECK (
                    (lease_id IS NULL) = (lease_until IS NULL)
                    AND (lease_id IS NULL) = (lease_scope_xid IS NULL)
                )
    """)
    op.execute("""
        CREATE INDEX extraction_lease_token ON core.extraction_pending (lease_id)
            WHERE lease_id IS NOT NULL
    """)

    op.execute("""
        CREATE INDEX extraction_active_lease
            ON core.extraction_pending (conversation_id, lease_scope_xid, lease_until)
            WHERE lease_id IS NOT NULL
    """)
    op.execute("""
        CREATE INDEX extraction_quote_ready
            ON core.extraction_pending (conversation_id, ready_at, event_seq)
            WHERE last_activity_at IS NULL
    """)


def downgrade() -> None:
    raise RuntimeError("Revision 0007 needs a forward fix to preserve active extraction leases")
