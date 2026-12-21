"""Track candidate source deletion independently of the review status."""

from alembic import op

revision = "0010"
down_revision = "0009"


def upgrade() -> None:
    op.execute("ALTER TABLE knowledge.candidates ADD COLUMN updated_at timestamptz")
    op.execute("UPDATE knowledge.candidates SET updated_at = COALESCE(decided_at, created_at)")
    op.execute("""
        ALTER TABLE knowledge.candidates
            ALTER COLUMN updated_at SET DEFAULT now(),
            ALTER COLUMN updated_at SET NOT NULL
    """)
    op.execute("""
        CREATE INDEX candidate_idle ON knowledge.candidates (updated_at, id)
            WHERE status = 'pending'
    """)
    op.execute(
        "ALTER TABLE knowledge.candidates ADD COLUMN source_redacted boolean NOT NULL DEFAULT false"
    )
    op.execute("""
        UPDATE knowledge.candidates SET source_redacted = true
         WHERE status = 'retracted' OR EXISTS (
             SELECT 1 FROM knowledge.candidate_events event
              WHERE event.candidate_id = candidates.id AND event.event = 'source_deleted'
         )
    """)


def downgrade() -> None:
    raise RuntimeError("Revision 0007 needs a forward fix to preserve candidate redaction state")
