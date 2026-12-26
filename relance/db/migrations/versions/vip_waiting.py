"""Tell the worker whether waiting work is from a VIP, without showing it any contact."""

from alembic import op

revision = "0033"
down_revision = "0032"


def upgrade() -> None:
    # The worker may read neither identities nor VIP marks. It learns one bit, for messages
    # that wait in an enabled conversation, and the mark is read as it is now.
    op.execute("""
        CREATE FUNCTION crm.vip_waiting(scope uuid, sources uuid[]) RETURNS boolean
        LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
            SELECT EXISTS (
                SELECT 1 FROM core.extraction_pending job
                  JOIN ingest.conversations conversation
                    ON conversation.id = job.conversation_id AND conversation.enabled
                  JOIN ingest.messages message
                    ON message.id = job.message_id AND message.conversation_id = conversation.id
                  JOIN ingest.identities identity ON identity.id = message.author_identity_id
                  JOIN crm.contact_prefs pref ON pref.contact_id = identity.contact_id
                 WHERE conversation.id = scope AND job.message_id = ANY(sources) AND pref.vip
            )
        $$
    """)
    op.execute("REVOKE ALL ON FUNCTION crm.vip_waiting(uuid, uuid[]) FROM PUBLIC")


def downgrade() -> None:
    op.execute("DROP FUNCTION crm.vip_waiting(uuid, uuid[])")
