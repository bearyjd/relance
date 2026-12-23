"""Keep a candidate whose source changed after the proposal out of the highlights."""

from alembic import op

revision = "0024"
down_revision = "0023"


def upgrade() -> None:
    # The review page hides the text of such a candidate, because the edit may have removed what
    # the text repeats. The same check now decides here. It also covers erased and missing
    # sources. Replacing the function in place keeps its owner and grants.
    op.execute("""
        CREATE OR REPLACE FUNCTION relay.pending_candidates(as_of timestamptz)
        RETURNS TABLE (ref bigint, name text, subject text, version text)
        LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog AS $$
            SELECT candidate.ref,
                   CASE WHEN conversation.channel = 'whatsapp' THEN '[WA] ' ELSE '' END
                       || COALESCE(contact.display_name, conversation.title),
                   candidate.subject, candidate.revision::text
              FROM knowledge.candidates candidate
              JOIN ingest.conversations conversation
                ON conversation.id = candidate.conversation_id
               AND conversation.enabled AND conversation.knowledge_enabled
              LEFT JOIN ingest.identities identity ON identity.id = candidate.identity_id
              LEFT JOIN ingest.contacts contact ON contact.id = identity.contact_id
              LEFT JOIN crm.contact_prefs pref ON pref.contact_id = contact.id
             WHERE candidate.status = 'pending' AND NOT candidate.source_redacted
               AND candidate.updated_at > as_of - interval '30 days'
               AND pref.ignored IS NOT TRUE
               AND EXISTS (
                   SELECT 1 FROM knowledge.candidate_sources citation
                    WHERE citation.candidate_id = candidate.id
               )
               AND knowledge.candidate_source_problem(candidate.id, conversation.id) IS NULL
             ORDER BY candidate.created_at, candidate.ref
        $$
    """)


def downgrade() -> None:
    raise RuntimeError("Revision 0024 needs a forward fix")
