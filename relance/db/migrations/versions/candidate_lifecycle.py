"""Track candidate source deletion independently of the review status."""

from alembic import op

revision = "0011"
down_revision = "0010"


def upgrade() -> None:
    op.execute("""
        ALTER TABLE ingest.conversations
            ADD COLUMN knowledge_generation bigint NOT NULL DEFAULT 1
    """)
    op.execute("""
        CREATE FUNCTION ingest.advance_knowledge_generation() RETURNS trigger
        LANGUAGE plpgsql SET search_path = pg_catalog AS $$
        BEGIN
            NEW.knowledge_generation := OLD.knowledge_generation;
            IF (NEW.enabled, NEW.knowledge_enabled, NEW.channel, NEW.type)
               IS DISTINCT FROM (OLD.enabled, OLD.knowledge_enabled, OLD.channel, OLD.type) THEN
                NEW.knowledge_generation := OLD.knowledge_generation + 1;
            END IF;
            RETURN NEW;
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER knowledge_generation BEFORE UPDATE ON ingest.conversations
        FOR EACH ROW EXECUTE FUNCTION ingest.advance_knowledge_generation()
    """)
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
    # A refresh replaces the approval proof. Keep every revision once offered for review,
    # without content, so expiry cannot be undone by offering an earlier citation again.
    op.execute("""
        CREATE TABLE knowledge.candidate_offers (
            candidate_id uuid NOT NULL REFERENCES knowledge.candidates ON DELETE CASCADE,
            message_id uuid NOT NULL,
            source_edited_at timestamptz
        )
    """)
    op.execute(
        "CREATE INDEX candidate_offers_candidate "
        "ON knowledge.candidate_offers (candidate_id, message_id)"
    )
    op.execute("""
        CREATE FUNCTION knowledge.record_candidate_offer() RETURNS trigger
        LANGUAGE plpgsql SET search_path = pg_catalog AS $$
        BEGIN
            INSERT INTO knowledge.candidate_offers (candidate_id, message_id, source_edited_at)
            VALUES (NEW.candidate_id, NEW.message_id, NEW.source_edited_at);
            RETURN NEW;
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER candidate_offer AFTER INSERT ON knowledge.candidate_sources
        FOR EACH ROW WHEN (NEW.source_version_set)
        EXECUTE FUNCTION knowledge.record_candidate_offer()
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
    raise RuntimeError("Revision 0011 needs a forward fix to preserve candidate redaction state")
