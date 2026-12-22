"""Remember which highlights were sent, and show the relay names and summaries only."""

from alembic import op

revision = "0018"
down_revision = "0017"


def upgrade() -> None:
    # One row per scheduled occurrence and one per item or candidate already announced. A row
    # without an outbound message is an occurrence that had nothing to say. No text is kept.
    op.execute("""
        CREATE TABLE relay.highlights (
            kind         text NOT NULL CHECK (kind IN
                           ('digest', 'alert', 'stale', 'candidates', 'weekly')),
            key          text NOT NULL,
            outbound_id  bigint REFERENCES relay.outbound ON DELETE CASCADE,
            claimed_at   timestamptz NOT NULL,
            PRIMARY KEY (kind, key)
        )
    """)
    op.execute("CREATE INDEX highlights_claimed ON relay.highlights (claimed_at)")
    op.execute("CREATE INDEX highlights_outbound ON relay.highlights (outbound_id)")
    # The relay may not read items, candidates or messages. These two functions run as their
    # owner and return the few fields a highlight may carry, for enabled conversations only.
    # A snooze that has run out counts as open from that moment, whether or not the row was woken.
    op.execute("""
        CREATE FUNCTION relay.open_items(since timestamptz, as_of timestamptz)
        RETURNS TABLE (ref bigint, kind text, channel text, name text, summary text,
                       due_at timestamptz, vip boolean, created_at timestamptz,
                       updated_at timestamptz, version text)
        LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog AS $$
            SELECT item.ref, item.kind, item.channel,
                   COALESCE(contact.display_name, conversation.title), item.summary, item.due_at,
                   COALESCE(pref.vip, false), item.created_at,
                   GREATEST(item.updated_at, item.snoozed_until),
                   crm.relay_item_version(item.id)
              FROM crm.items item
              JOIN ingest.conversations conversation
                ON conversation.id = item.conversation_id AND conversation.enabled
              LEFT JOIN ingest.identities identity ON identity.id = item.identity_id
              LEFT JOIN ingest.contacts contact ON contact.id = identity.contact_id
              LEFT JOIN crm.contact_prefs pref ON pref.contact_id = contact.id
             WHERE (item.status = 'open'
                    OR (item.status = 'snoozed' AND item.snoozed_until <= as_of))
               AND item.kind <> 'fyi' AND NOT item.source_redacted
               AND item.created_at >= since AND pref.ignored IS NOT TRUE
               AND NOT EXISTS (
                   SELECT 1 FROM crm.item_source_privacy link
                     LEFT JOIN ingest.messages message ON message.id = link.message_id
                      AND message.conversation_id = conversation.id
                    WHERE link.item_id = item.id
                      AND (message.id IS NULL OR message.erased_reason = 'remote')
               )
             ORDER BY item.created_at, item.ref
        $$
    """)
    op.execute("REVOKE ALL ON FUNCTION relay.open_items(timestamptz, timestamptz) FROM PUBLIC")
    op.execute("""
        CREATE FUNCTION relay.pending_candidates(as_of timestamptz)
        RETURNS TABLE (ref bigint, name text, subject text, version text)
        LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog AS $$
            SELECT candidate.ref, COALESCE(contact.display_name, conversation.title),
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
    op.execute("REVOKE ALL ON FUNCTION relay.pending_candidates(timestamptz) FROM PUBLIC")


def downgrade() -> None:
    raise RuntimeError("Revision 0018 needs a forward fix to preserve which highlights were sent")
