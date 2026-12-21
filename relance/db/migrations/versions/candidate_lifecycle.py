"""Track candidate source deletion independently of the review status."""

from alembic import op

revision = "0010"
down_revision = "0009"


def upgrade() -> None:
    op.execute("""
        ALTER TABLE knowledge.candidates
            ADD COLUMN updated_at timestamptz,
            ADD COLUMN original_subject text,
            ADD COLUMN original_body text,
            ADD COLUMN revision bigint NOT NULL DEFAULT 1 CHECK (revision > 0)
    """)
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

    op.execute("""
        ALTER TABLE knowledge.candidate_sources
            ADD COLUMN source_version_set boolean NOT NULL DEFAULT false,
            ADD COLUMN source_edited_at timestamptz,
            ADD COLUMN source_quote_author_key text,
            ADD COLUMN source_quote_ts_ms bigint
    """)
    op.execute("""
        ALTER TABLE knowledge.candidate_dependencies
            ADD COLUMN source_version_set boolean NOT NULL DEFAULT false,
            ADD COLUMN source_edited_at timestamptz,
            ADD COLUMN source_quote_author_key text,
            ADD COLUMN source_quote_ts_ms bigint
    """)
    op.execute("""
        WITH prior AS (
            SELECT DISTINCT entry.note_id, entry.sink, entry.target_ref
              FROM knowledge.sink_deliveries entry
              JOIN knowledge.notes note ON note.id = entry.note_id
             WHERE entry.op = 'upsert' AND note.source_redacted
        )
        INSERT INTO knowledge.sink_deliveries (note_id, sink, op, target_ref)
        SELECT prior.note_id, prior.sink, 'retract', prior.target_ref FROM prior
         WHERE NOT EXISTS (
             SELECT 1 FROM knowledge.sink_deliveries existing
              WHERE existing.note_id = prior.note_id AND existing.sink = prior.sink
                AND existing.op = 'retract'
                AND existing.target_ref IS NOT DISTINCT FROM prior.target_ref
         )
    """)
    op.execute("""
        DELETE FROM knowledge.sink_deliveries entry USING knowledge.notes note
         WHERE entry.note_id = note.id AND note.source_redacted
           AND entry.op = 'upsert' AND entry.status <> 'done'
    """)


def downgrade() -> None:
    raise RuntimeError("Revision 0007 needs a forward fix to preserve candidate redaction state")
