"""Let the vault service claim approved notes and removals through scoped functions."""

from alembic import op

revision = "0020"
down_revision = "0019"


def upgrade() -> None:
    op.execute("ALTER TABLE knowledge.sink_deliveries ADD COLUMN retry_at timestamptz")
    op.execute("""
        CREATE INDEX sink_deliveries_pending ON knowledge.sink_deliveries (sink, op, id)
            WHERE status = 'pending'
    """)
    # The rules of the notes page, except that a source removed by retention keeps its note. A
    # source that is missing altogether counts as erased.
    op.execute("""
        CREATE FUNCTION knowledge.vault_note_allowed(note_key uuid) RETURNS boolean
        LANGUAGE sql STABLE SET search_path = pg_catalog AS $$
            SELECT EXISTS (
                SELECT 1 FROM knowledge.notes note
                  LEFT JOIN ingest.conversations scope ON scope.id = note.conversation_id
                  LEFT JOIN knowledge.candidates candidate
                    ON candidate.id = note.candidate_id
                   AND candidate.conversation_id = note.conversation_id
                 WHERE note.id = note_key AND NOT note.source_redacted
                   AND CASE note.origin
                       WHEN 'candidate' THEN scope.enabled AND scope.knowledge_enabled
                            AND candidate.status = 'approved' AND NOT candidate.source_redacted
                            AND EXISTS (
                                SELECT 1 FROM knowledge.candidate_source_privacy history
                                 WHERE history.candidate_id = candidate.id
                            ) AND NOT EXISTS (
                                SELECT 1 FROM knowledge.candidate_source_privacy history
                                  LEFT JOIN ingest.messages source
                                    ON source.id = history.message_id
                                   AND source.conversation_id = note.conversation_id
                                 WHERE history.candidate_id = candidate.id
                                   AND (source.id IS NULL OR (source.body_enc IS NULL
                                        AND source.erased_reason IS DISTINCT FROM 'retention'))
                            )
                       WHEN 'web' THEN scope.enabled
                       ELSE note.conversation_id IS NULL OR scope.enabled
                   END
            ) AND NOT EXISTS (
                SELECT 1 FROM knowledge.sink_deliveries removal
                 WHERE removal.note_id = note_key AND removal.sink = 'vault'
                   AND removal.op = 'retract'
            )
        $$
    """)
    op.execute("REVOKE ALL ON FUNCTION knowledge.vault_note_allowed(uuid) FROM PUBLIC")
    # A note that may not be written now stays pending, so it is delivered if consent returns.
    op.execute("""
        CREATE FUNCTION knowledge.claim_vault_delivery(
            checked_at timestamptz, removals_only boolean
        ) RETURNS TABLE (
            delivery bigint, op text, note uuid, person boolean, subject text, body text
        ) LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
        DECLARE
            waiting record;
        BEGIN
            IF current_setting('transaction_isolation') <> 'read committed' THEN
                RAISE EXCEPTION 'Vault deliveries require read committed isolation'
                    USING ERRCODE = '22023';
            END IF;
            RETURN QUERY
            SELECT entry.id, entry.op, entry.note_id, NULL::boolean, NULL::text, NULL::text
              FROM knowledge.sink_deliveries entry
             WHERE entry.sink = 'vault' AND entry.op = 'retract' AND entry.status = 'pending'
               AND (entry.retry_at IS NULL OR entry.retry_at <= checked_at)
             ORDER BY entry.id LIMIT 1 FOR UPDATE SKIP LOCKED;
            IF FOUND OR removals_only THEN
                RETURN;
            END IF;
            SELECT entry.id, note.conversation_id INTO waiting
              FROM knowledge.sink_deliveries entry
              JOIN knowledge.notes note ON note.id = entry.note_id
             WHERE entry.sink = 'vault' AND entry.op = 'upsert' AND entry.status = 'pending'
               AND (entry.retry_at IS NULL OR entry.retry_at <= checked_at)
               AND knowledge.vault_note_allowed(note.id)
             ORDER BY entry.id LIMIT 1;
            IF NOT FOUND THEN
                RETURN;
            END IF;
            -- Consent changes and erasures lock this row exclusively, so neither can commit
            -- between the check below and the file being written. A stalled disk must not hold
            -- them up, so the server ends a transaction left idle for five seconds.
            PERFORM set_config('idle_in_transaction_session_timeout', '5000', true);
            PERFORM 1 FROM ingest.conversations scope
             WHERE scope.id = waiting.conversation_id FOR SHARE;
            RETURN QUERY
            SELECT entry.id, entry.op, entry.note_id,
                   note.contact_id IS NOT NULL OR COALESCE(candidate.kind = 'person_fact', false),
                   note.subject, note.body
              FROM knowledge.sink_deliveries entry
              JOIN knowledge.notes note ON note.id = entry.note_id
              LEFT JOIN knowledge.candidates candidate ON candidate.id = note.candidate_id
             WHERE entry.id = waiting.id AND entry.status = 'pending'
               AND knowledge.vault_note_allowed(note.id)
               FOR UPDATE OF entry SKIP LOCKED;
        END;
        $$
    """)
    op.execute(
        "REVOKE ALL ON FUNCTION knowledge.claim_vault_delivery(timestamptz, boolean) FROM PUBLIC"
    )
    op.execute("""
        CREATE FUNCTION knowledge.finish_vault_delivery(
            delivery bigint, finished_at timestamptz, failure text
        ) RETURNS void LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog AS $$
            UPDATE knowledge.sink_deliveries entry
               SET attempts = entry.attempts + 1, last_error = left(failure, 100),
                   status = CASE WHEN failure IS NULL THEN 'done' ELSE 'pending' END,
                   delivered_at = CASE WHEN failure IS NULL THEN finished_at END,
                   retry_at = CASE WHEN failure IS NOT NULL THEN finished_at
                       + least(5 * 2 ^ least(entry.attempts, 10), 3600) * interval '1 second' END
             WHERE entry.id = delivery AND entry.sink = 'vault' AND entry.status = 'pending'
        $$
    """)
    op.execute(
        "REVOKE ALL ON FUNCTION knowledge.finish_vault_delivery(bigint, timestamptz, text) "
        "FROM PUBLIC"
    )


def downgrade() -> None:
    raise RuntimeError("Revision 0020 needs a forward fix to preserve vault delivery rules")
