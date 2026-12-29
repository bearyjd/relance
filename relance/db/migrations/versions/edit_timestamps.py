"""Remember which timestamps name a Signal message that was edited."""

from alembic import op
from sqlalchemy import text

revision = "0036"
down_revision = "0035"

REQUEST = "core.web_request_purge(text, uuid, text)"
ANCHOR = "DELETE FROM ingest.signal_numbers WHERE identity_id = ANY(scope.identity_ids);"


def upgrade() -> None:
    # A later edit, a delete, a reaction or a quote can name any edit of a message instead of the
    # message itself. One row per edit: its time, and the time it named, which is the message or
    # an earlier edit. IDs and times only. Keyed by author like a tombstone, because an edit can
    # arrive before what it names. Each time is later than the one it named, so a chain ends.
    op.execute("""
        CREATE TABLE ingest.edit_timestamps (
            conversation_id  uuid NOT NULL REFERENCES ingest.conversations ON DELETE CASCADE,
            author_aci       text NOT NULL,
            edit_ts_ms       bigint NOT NULL,
            target_ts_ms     bigint NOT NULL,
            PRIMARY KEY (conversation_id, author_aci, edit_ts_ms),
            CHECK (edit_ts_ms > target_ts_ms)
        )
    """)
    op.execute(
        "CREATE INDEX edit_timestamps_target "
        "ON ingest.edit_timestamps (conversation_id, author_aci, target_ts_ms)"
    )
    # Until now only an edit that named the message itself was applied, and `edited_at` is its
    # time. That recovers one edit of each message already stored. A deletion that named an edit
    # and was received before this is not applied: no installation then held real messages.
    op.execute("""
        INSERT INTO ingest.edit_timestamps
            (conversation_id, author_aci, edit_ts_ms, target_ts_ms)
        SELECT message.conversation_id, author.aci, stamp.ms, message.sent_ts_ms
          FROM ingest.messages message
          LEFT JOIN ingest.identities identity
            ON identity.id = message.author_identity_id
           AND identity.channel = 'signal' AND identity.kind = 'aci'
         CROSS JOIN LATERAL (
               SELECT CASE WHEN message.from_me THEN (
                          SELECT value ->> 'owner' FROM core.settings
                           WHERE key = 'compose_deployment')
                      ELSE identity.value END AS aci) author
         CROSS JOIN LATERAL (
               SELECT (extract(epoch FROM message.edited_at) * 1000)::bigint AS ms) stamp
         WHERE message.channel = 'signal' AND message.erased_reason IS DISTINCT FROM 'remote'
           AND author.aci IS NOT NULL AND stamp.ms > message.sent_ts_ms
           -- A contact whose purge is under way has this in place of its identity.
           AND author.aci NOT LIKE 'purge:%'
        ON CONFLICT DO NOTHING
    """)
    # The purge of a contact forgets these with the tombstones. That of a conversation cascades.
    query = text("SELECT pg_get_functiondef(CAST(:signature AS regprocedure))")
    definition = op.get_bind().execute(query, {"signature": REQUEST}).scalar_one()
    if definition.count(ANCHOR) != 1:
        raise RuntimeError(f"Unexpected definition of {REQUEST}")
    forget = """DELETE FROM ingest.edit_timestamps gone USING ingest.identities identity
             WHERE identity.id = ANY(scope.identity_ids) AND identity.channel = 'signal'
               AND gone.author_aci = identity.value;
            """
    op.execute(definition.replace(ANCHOR, forget + ANCHOR))


def downgrade() -> None:
    raise RuntimeError("Revision 0036 needs a forward fix to preserve edit times")
