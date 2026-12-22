"""Make candidate decisions one checked database operation that the browser can call."""

from alembic import op

revision = "0014"
down_revision = "0013"


def upgrade() -> None:
    # One predicate decides whether a candidate's sources are current, for the review page and
    # for approval alike. Every current citation needs a recorded revision, and every recorded
    # revision must match its message. Dependency rows without a revision are history kept for
    # erasure after a refresh, and any erased or missing source blocks approval.
    op.execute("""
        CREATE FUNCTION knowledge.candidate_source_problem(candidate_key uuid, scope uuid)
        RETURNS text LANGUAGE sql STABLE SET search_path = pg_catalog AS $$
            SELECT CASE
                WHEN NOT EXISTS (
                    SELECT 1 FROM knowledge.candidate_dependencies proof
                     WHERE proof.candidate_id = candidate_key AND proof.source_version_set
                ) THEN 'The candidate has no available sources'
                WHEN EXISTS (
                    SELECT 1 FROM knowledge.candidate_source_privacy history
                      LEFT JOIN ingest.messages source ON source.id = history.message_id
                       AND source.conversation_id = scope
                     WHERE history.candidate_id = candidate_key
                       AND (source.id IS NULL OR source.body_enc IS NULL)
                ) OR EXISTS (
                    SELECT 1 FROM knowledge.candidate_sources citation
                      LEFT JOIN knowledge.candidate_dependencies proof
                        ON proof.candidate_id = citation.candidate_id
                       AND proof.message_id = citation.message_id
                     WHERE citation.candidate_id = candidate_key
                       AND proof.source_version_set IS DISTINCT FROM true
                ) OR EXISTS (
                    SELECT 1 FROM knowledge.candidate_dependencies proof
                      LEFT JOIN ingest.messages source ON source.id = proof.message_id
                       AND source.conversation_id = scope
                     WHERE proof.candidate_id = candidate_key AND proof.source_version_set
                       AND (source.id IS NULL
                            OR source.edited_at IS DISTINCT FROM proof.source_edited_at
                            OR source.quote_author_key
                               IS DISTINCT FROM proof.source_quote_author_key
                            OR source.quote_ts_ms IS DISTINCT FROM proof.source_quote_ts_ms)
                ) THEN 'The candidate has unavailable sources'
            END
        $$
    """)
    op.execute("REVOKE ALL ON FUNCTION knowledge.candidate_source_problem(uuid, uuid) FROM PUBLIC")
    # Decisions run as the function owner. The browser has no direct write access to candidates,
    # their events, notes or vault deliveries, so every transition, audit row and note goes
    # through these checks. Refusals make no writes and return a code with an owner message.
    op.execute("""
        CREATE FUNCTION knowledge.decide_candidate(
            scope uuid, candidate_ref bigint, decision text, expected_revision bigint,
            new_subject text, new_body text
        ) RETURNS TABLE (status text, note_id uuid, code text, refusal text)
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
        DECLARE
            chosen record;
            checked_at timestamptz;
            cutoff timestamptz;
            target text;
            subject_text text;
            body_text text;
            problem text;
            note_key uuid;
        BEGIN
            IF current_setting('transaction_isolation') <> 'read committed' THEN
                RETURN QUERY SELECT NULL::text, NULL::uuid, 'invalid',
                    'Candidate decisions require read committed isolation';
                RETURN;
            END IF;
            IF decision IS NULL OR decision NOT IN ('edit', 'approve', 'reject', 'undo')
               OR expected_revision IS NULL OR expected_revision < 1
               OR (decision = 'edit') <> (new_subject IS NOT NULL OR new_body IS NOT NULL) THEN
                RETURN QUERY SELECT NULL::text, NULL::uuid, 'invalid', 'Invalid candidate decision';
                RETURN;
            END IF;
            IF decision = 'edit' THEN
                subject_text := btrim(new_subject);
                body_text := btrim(new_body);
                IF subject_text IS NULL OR body_text IS NULL
                   OR char_length(subject_text) NOT BETWEEN 1 AND 200
                   OR char_length(body_text) NOT BETWEEN 1 AND 4000 THEN
                    RETURN QUERY SELECT NULL::text, NULL::uuid, 'invalid',
                        'Candidate text is empty or exceeds its size limit';
                    RETURN;
                END IF;
            END IF;
            -- Ingest mutations and staging lock the conversation row FOR UPDATE before touching
            -- messages or candidates. This lock conflicts with both and with other decisions.
            PERFORM 1 FROM ingest.conversations conversation
             WHERE conversation.id = scope
               AND conversation.enabled AND conversation.knowledge_enabled
               FOR NO KEY UPDATE;
            IF NOT FOUND THEN
                RETURN QUERY SELECT NULL::text, NULL::uuid, 'not_found',
                    'No candidate matches this conversation and reference';
                RETURN;
            END IF;
            SELECT candidate.id, candidate.kind, candidate.subject, candidate.body,
                   candidate.original_subject, candidate.original_body, candidate.status,
                   candidate.source_redacted, candidate.updated_at, candidate.decided_at,
                   candidate.revision
              INTO chosen FROM knowledge.candidates candidate
             WHERE candidate.conversation_id = scope AND candidate.ref = candidate_ref
               FOR UPDATE;
            IF NOT FOUND THEN
                RETURN QUERY SELECT NULL::text, NULL::uuid, 'not_found',
                    'No candidate matches this conversation and reference';
                RETURN;
            END IF;
            -- Take the clock after both locks, so a wait cannot carry a candidate past its window.
            checked_at := clock_timestamp();
            cutoff := checked_at - interval '30 days';
            IF chosen.source_redacted THEN
                RETURN QUERY SELECT NULL::text, NULL::uuid, 'deleted',
                    'The candidate source has been deleted';
                RETURN;
            END IF;
            IF chosen.revision <> expected_revision THEN
                RETURN QUERY SELECT NULL::text, NULL::uuid, 'changed',
                    'The candidate changed since its review';
                RETURN;
            END IF;
            IF chosen.status = 'pending' AND chosen.updated_at <= cutoff THEN
                RETURN QUERY SELECT NULL::text, NULL::uuid, 'expired', 'The candidate has expired';
                RETURN;
            END IF;
            IF chosen.status = 'rejected'
               AND (chosen.decided_at IS NULL OR chosen.decided_at <= cutoff) THEN
                RETURN QUERY SELECT NULL::text, NULL::uuid, 'expired',
                    'The rejected candidate is outside its review window';
                RETURN;
            END IF;
            target := CASE
                WHEN decision = 'undo' AND chosen.status = 'rejected' THEN 'pending'
                WHEN chosen.status = 'pending' AND decision = 'approve' THEN 'approved'
                WHEN chosen.status = 'pending' AND decision = 'reject' THEN 'rejected'
                WHEN chosen.status = 'pending' AND decision = 'edit' THEN 'pending'
            END;
            IF target IS NULL THEN
                RETURN QUERY SELECT NULL::text, NULL::uuid, 'state',
                    'Candidate action is unavailable in its current state';
                RETURN;
            END IF;
            subject_text := COALESCE(subject_text, chosen.subject);
            body_text := COALESCE(body_text, chosen.body);
            IF target = 'approved' THEN
                IF EXISTS (
                    SELECT 1 FROM knowledge.candidates other
                     WHERE other.conversation_id = scope AND other.kind = chosen.kind
                       AND other.id <> chosen.id AND other.status = 'rejected'
                       AND NOT other.source_redacted AND other.decided_at > cutoff
                       AND ((subject_text, body_text) IN
                                ((other.subject, other.body),
                                 (other.original_subject, other.original_body))
                            OR (chosen.original_subject, chosen.original_body) IN
                                ((other.subject, other.body),
                                 (other.original_subject, other.original_body)))
                ) THEN
                    RETURN QUERY SELECT NULL::text, NULL::uuid, 'rejected_match',
                        'Matching text was rejected. Undo that rejection first';
                    RETURN;
                END IF;
                problem := knowledge.candidate_source_problem(chosen.id, scope);
                IF problem IS NOT NULL THEN
                    RETURN QUERY SELECT NULL::text, NULL::uuid, 'sources', problem;
                    RETURN;
                END IF;
            END IF;
            UPDATE knowledge.candidates candidate
               SET subject = subject_text, body = body_text, status = target,
                   updated_at = checked_at, revision = candidate.revision + 1,
                   decided_at = CASE WHEN target IN ('approved', 'rejected')
                                     THEN checked_at END
             WHERE candidate.id = chosen.id;
            INSERT INTO knowledge.candidate_events
                (candidate_id, actor, event, from_status, to_status)
                VALUES (chosen.id, 'user', decision, chosen.status, target);
            IF target = 'approved' THEN
                INSERT INTO knowledge.notes (candidate_id, conversation_id, origin, subject, body)
                    VALUES (chosen.id, scope, 'candidate', subject_text, body_text)
                    RETURNING id INTO note_key;
                INSERT INTO knowledge.sink_deliveries (note_id, sink, op)
                    VALUES (note_key, 'vault', 'upsert');
            END IF;
            RETURN QUERY SELECT target, note_key, NULL::text, NULL::text;
        END;
        $$
    """)
    op.execute(
        "REVOKE ALL ON FUNCTION "
        "knowledge.decide_candidate(uuid, bigint, text, bigint, text, text) FROM PUBLIC"
    )


def downgrade() -> None:
    raise RuntimeError("Revision 0014 needs a forward fix to preserve candidate review rules")
