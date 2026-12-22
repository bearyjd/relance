"""Tell the relay the channel of a candidate, so that WhatsApp ones can be marked."""

from alembic import op

revision = "0022"
down_revision = "0021"


def upgrade() -> None:
    # The highlight's candidate rows hold a number, a name and a subject, so the mark is part of
    # the name. Replacing the function in place keeps its owner and grants.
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
               AND NOT EXISTS (
                   SELECT 1 FROM knowledge.candidate_source_privacy history
                     LEFT JOIN ingest.messages source ON source.id = history.message_id
                      AND source.conversation_id = conversation.id
                    WHERE history.candidate_id = candidate.id
                      AND (source.id IS NULL OR source.body_enc IS NULL)
               )
             ORDER BY candidate.created_at, candidate.ref
        $$
    """)
    # A command answers about one candidate by number. It learns the channel and nothing else,
    # under the same consent as a decision.
    op.execute("""
        CREATE FUNCTION knowledge.relay_candidate_channel(candidate_ref bigint) RETURNS text
        LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog AS $$
            SELECT conversation.channel
              FROM knowledge.candidates candidate
              JOIN ingest.conversations conversation
                ON conversation.id = candidate.conversation_id
               AND conversation.enabled AND conversation.knowledge_enabled
             WHERE candidate.ref = candidate_ref
        $$
    """)
    op.execute("REVOKE ALL ON FUNCTION knowledge.relay_candidate_channel(bigint) FROM PUBLIC")


def downgrade() -> None:
    raise RuntimeError("Revision 0022 needs a forward fix")
