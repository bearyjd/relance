"""Let a restored database clear note files that it does not know from the vault."""

from alembic import op

revision = "0029"
down_revision = "0028"

CLAIM = "knowledge.claim_vault_delivery(timestamptz, boolean)"


def upgrade() -> None:
    # A sweep belongs to no note. Like the removals of a purge it has no row in knowledge.notes,
    # so every purge stays open until the vault has finished it.
    op.execute("""
        ALTER TABLE knowledge.sink_deliveries
            DROP CONSTRAINT sink_deliveries_op_check,
            ADD CONSTRAINT sink_deliveries_op_check CHECK (op IN ('upsert', 'retract', 'sweep'))
    """)
    # The notes whose files may stay: IDs only. Turning consent off leaves written files alone.
    op.execute("""
        CREATE FUNCTION knowledge.vault_known_notes() RETURNS SETOF uuid
        LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog AS $$
            SELECT note.id FROM knowledge.notes note
             WHERE NOT note.source_redacted AND NOT EXISTS (
                 SELECT 1 FROM knowledge.sink_deliveries removal
                  WHERE removal.note_id = note.id AND removal.sink = 'vault'
                    AND removal.op = 'retract')
        $$
    """)
    op.execute("REVOKE ALL ON FUNCTION knowledge.vault_known_notes() FROM PUBLIC")
    # As in revision 0020, except that a sweep is claimed like a removal.
    op.execute("""
        CREATE OR REPLACE FUNCTION knowledge.claim_vault_delivery(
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
             WHERE entry.sink = 'vault' AND entry.op IN ('retract', 'sweep')
               AND entry.status = 'pending'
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
    op.execute(f"REVOKE ALL ON FUNCTION {CLAIM} FROM PUBLIC")


def downgrade() -> None:
    raise RuntimeError("Revision 0029 needs a forward fix to preserve unfinished sweeps")
