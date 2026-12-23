"""Erase message bodies after a number of days, without treating that as a delete."""

from alembic import op
from sqlalchemy import text

revision = "0025"
down_revision = "0024"

GONE = "source.body_enc IS NULL)"
GONE_UNLESS_EXPIRED = (
    "(source.body_enc IS NULL AND source.erased_reason IS DISTINCT FROM 'retention'))"
)


def _revise(signature: str, old: str, new: str, count: int) -> None:
    """Change one condition of a stored function in place, which keeps its owner and grants."""
    query = text("SELECT pg_get_functiondef(CAST(:signature AS regprocedure))")
    definition = op.get_bind().execute(query, {"signature": signature}).scalar_one()
    if definition.count(old) != count:
        raise RuntimeError(f"Unexpected definition of {signature}")
    op.execute(definition.replace(old, new))


def upgrade() -> None:
    # Revision 0024 may have changed messages in this transaction. Their deferred trigger has to run
    # before the table can be altered.
    op.execute("SET CONSTRAINTS ALL IMMEDIATE")
    # Retention counts from when Relance stored a message. The sender chooses the sent time: a
    # date far ahead would never expire, and imported history would expire on arrival.
    op.execute(
        "ALTER TABLE ingest.messages ADD COLUMN stored_at timestamptz NOT NULL DEFAULT now()"
    )
    # This is not a change to the messages, so it must not make typed commands stale.
    op.execute("ALTER TABLE ingest.messages DISABLE TRIGGER settled")
    op.execute("""
        UPDATE ingest.messages message SET stored_at = first.at
          FROM (SELECT event.message_id, min(event.created_at) AS at FROM ingest.events event
                 WHERE event.type = 'message.created' GROUP BY event.message_id) first
         WHERE first.message_id = message.id
    """)
    op.execute("ALTER TABLE ingest.messages ENABLE TRIGGER settled")
    op.execute("SET CONSTRAINTS ALL DEFERRED")
    op.execute("""
        CREATE INDEX messages_body_age ON ingest.messages (conversation_id, stored_at)
            WHERE body_enc IS NOT NULL
    """)
    # Erase one batch in one conversation, whether or not it is enabled. A conversation that
    # another transaction holds is left for the next run. The quote reference stays: it holds no
    # text, and a later delete of the quoted message must still reach what was derived from it.
    op.execute("""
        CREATE FUNCTION ingest.expire_bodies(
            as_of timestamptz, keep_days integer, batch integer
        ) RETURNS integer
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
        DECLARE
            scope uuid;
            cutoff timestamptz;
            gone uuid[];
        BEGIN
            IF as_of IS NULL OR keep_days IS NULL OR keep_days NOT BETWEEN 1 AND 3650
               OR batch IS NULL OR batch NOT BETWEEN 1 AND 500
               OR current_setting('transaction_isolation') <> 'read committed' THEN
                RAISE EXCEPTION 'Invalid retention run' USING ERRCODE = '22023';
            END IF;
            -- Hours, because a day added in a session time zone can be 23 or 25 of them.
            SELECT conversation.id, as_of - make_interval(
                       hours => 24 * least(COALESCE(conversation.retention_days, keep_days), 3650))
              INTO scope, cutoff
              FROM ingest.conversations conversation
             WHERE EXISTS (
                 SELECT 1 FROM ingest.messages message
                  WHERE message.conversation_id = conversation.id
                    AND message.body_enc IS NOT NULL
                    AND message.stored_at <= as_of - make_interval(hours => 24 * least(
                            COALESCE(conversation.retention_days, keep_days), 3650))
             )
             ORDER BY conversation.id LIMIT 1 FOR UPDATE SKIP LOCKED;
            IF NOT FOUND THEN
                RETURN 0;
            END IF;
            WITH expired AS (
                UPDATE ingest.messages message
                   SET body_enc = NULL, erased_at = now(), erased_reason = 'retention'
                 WHERE message.id IN (
                     SELECT due.id FROM ingest.messages due
                      WHERE due.conversation_id = scope AND due.body_enc IS NOT NULL
                        AND due.stored_at <= cutoff
                      ORDER BY due.stored_at, due.id LIMIT batch)
                RETURNING message.id
            ) SELECT COALESCE(array_agg(expired.id), '{}') INTO gone FROM expired;
            DELETE FROM ingest.attachments WHERE message_id = ANY(gone);
            DELETE FROM ingest.reactions WHERE message_id = ANY(gone);
            -- Last, because this lock also holds up Signal ingest until commit.
            PERFORM pg_advisory_xact_lock(72, 2);
            INSERT INTO ingest.events (type, conversation_id, message_id)
            SELECT 'message.expired', scope, entry.id FROM unnest(gone) AS entry(id);
            RETURN cardinality(gone);
        END;
        $$
    """)
    op.execute(
        "REVOKE ALL ON FUNCTION ingest.expire_bodies(timestamptz, integer, integer) FROM PUBLIC"
    )
    # A candidate or a rejection outlives the text it came from, as its note already does.
    _revise("knowledge.candidate_source_problem(uuid, uuid)", GONE, GONE_UNLESS_EXPIRED, 1)
    _revise(
        "knowledge.decide_candidate(uuid, bigint, text, bigint, text, text)",
        GONE,
        GONE_UNLESS_EXPIRED,
        2,
    )
    _revise("relay.pending_candidates(timestamptz)", GONE, GONE_UNLESS_EXPIRED, 1)
    # A message deleted for everyone after its body expired must still count as deleted.
    _revise(
        "ingest.web_import_messages(uuid, text, text, text, integer, uuid[], uuid[], bigint[], "
        "integer[], text[], bytea[], integer, uuid[])",
        "AND message.erased_at IS NULL",
        "AND message.erased_reason IS DISTINCT FROM 'remote'",
        1,
    )


def downgrade() -> None:
    raise RuntimeError("Revision 0025 needs a forward fix to preserve message ages")
