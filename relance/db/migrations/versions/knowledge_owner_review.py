"""Let the browser review candidates while note creation stays behind one checked function."""

from alembic import op

revision = "0014"
down_revision = "0013"


def upgrade() -> None:
    # The browser may change a candidate's text and status, but only this function creates the
    # note and its vault delivery. It repeats the approval checks, so a status written directly
    # cannot reach the vault without current consent and every model-visible source.
    op.execute("""
        CREATE FUNCTION knowledge.web_record_approval(candidate_key uuid)
        RETURNS TABLE (note_id uuid, refusal text)
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
        DECLARE
            scope uuid;
            chosen record;
            note_key uuid;
            totals record;
            proven bigint;
        BEGIN
            -- Lock the conversation before the candidate, in the same order as ingest.
            SELECT candidate.conversation_id INTO scope
              FROM knowledge.candidates candidate WHERE candidate.id = candidate_key;
            PERFORM 1 FROM ingest.conversations conversation
             WHERE conversation.id = scope
               AND conversation.enabled AND conversation.knowledge_enabled
               FOR SHARE;
            IF NOT FOUND THEN
                RETURN QUERY SELECT NULL::uuid, 'Knowledge is off for this conversation'::text;
                RETURN;
            END IF;
            SELECT candidate.id, candidate.conversation_id, candidate.kind, candidate.subject,
                   candidate.body, candidate.original_subject, candidate.original_body,
                   candidate.status, candidate.source_redacted
              INTO chosen FROM knowledge.candidates candidate
             WHERE candidate.id = candidate_key FOR UPDATE;
            IF NOT FOUND OR chosen.conversation_id <> scope OR chosen.status <> 'approved'
               OR chosen.source_redacted THEN
                RETURN QUERY SELECT NULL::uuid, 'The candidate is not approved'::text;
                RETURN;
            END IF;
            IF EXISTS (SELECT 1 FROM knowledge.notes note WHERE note.candidate_id = chosen.id) THEN
                RETURN QUERY SELECT NULL::uuid, 'The candidate already has a note'::text;
                RETURN;
            END IF;
            IF EXISTS (
                SELECT 1 FROM knowledge.candidates other
                 WHERE other.conversation_id = chosen.conversation_id
                   AND other.kind = chosen.kind AND other.id <> chosen.id
                   AND other.status = 'rejected' AND NOT other.source_redacted
                   AND other.decided_at > clock_timestamp() - interval '30 days'
                   AND ((chosen.subject, chosen.body) IN
                            ((other.subject, other.body),
                             (other.original_subject, other.original_body))
                        OR (chosen.original_subject, chosen.original_body) IN
                            ((other.subject, other.body),
                             (other.original_subject, other.original_body)))
            ) THEN
                RETURN QUERY SELECT NULL::uuid,
                    'Matching text was rejected. Undo that rejection first'::text;
                RETURN;
            END IF;
            SELECT count(*) FILTER (WHERE proof.source_version_set) AS linked,
                   count(*) FILTER (
                       WHERE source.body_enc IS NULL
                          OR (citation.message_id IS NOT NULL
                              AND proof.source_version_set IS DISTINCT FROM true)
                   ) AS unavailable
              INTO totals
              FROM knowledge.candidate_source_privacy history
              LEFT JOIN knowledge.candidate_dependencies proof
                ON proof.candidate_id = history.candidate_id
               AND proof.message_id = history.message_id
              LEFT JOIN knowledge.candidate_sources citation
                ON citation.candidate_id = history.candidate_id
               AND citation.message_id = history.message_id
              LEFT JOIN ingest.messages source
                ON source.id = history.message_id
               AND source.conversation_id = chosen.conversation_id
             WHERE history.candidate_id = chosen.id;
            IF totals.linked IS NULL OR totals.linked = 0 THEN
                RETURN QUERY SELECT NULL::uuid, 'The candidate has no available sources'::text;
                RETURN;
            END IF;
            SELECT count(*) INTO proven
              FROM knowledge.candidate_dependencies link
              JOIN ingest.messages source ON source.id = link.message_id
               AND source.conversation_id = chosen.conversation_id
               AND source.body_enc IS NOT NULL
             WHERE link.candidate_id = chosen.id AND link.source_version_set
               AND source.edited_at IS NOT DISTINCT FROM link.source_edited_at
               AND source.quote_author_key IS NOT DISTINCT FROM link.source_quote_author_key
               AND source.quote_ts_ms IS NOT DISTINCT FROM link.source_quote_ts_ms;
            IF totals.unavailable > 0 OR proven <> totals.linked THEN
                RETURN QUERY SELECT NULL::uuid, 'The candidate has unavailable sources'::text;
                RETURN;
            END IF;
            INSERT INTO knowledge.notes (candidate_id, conversation_id, origin, subject, body)
                VALUES (chosen.id, chosen.conversation_id, 'candidate', chosen.subject, chosen.body)
                RETURNING id INTO note_key;
            INSERT INTO knowledge.sink_deliveries (note_id, sink, op)
                VALUES (note_key, 'vault', 'upsert');
            RETURN QUERY SELECT note_key, NULL::text;
        END;
        $$
    """)
    op.execute("REVOKE ALL ON FUNCTION knowledge.web_record_approval(uuid) FROM PUBLIC")


def downgrade() -> None:
    raise RuntimeError("Revision 0014 needs a forward fix to preserve candidate review rules")
