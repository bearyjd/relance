"""Hand a suggested reply from the worker to the relay, and keep its text only until then."""

from alembic import op

revision = "0027"
down_revision = "0026"

SIGNATURES = (
    "relay.draft_current(relay.drafts)",
    "relay.request_draft(bigint)",
    "relay.waiting_drafts()",
    "relay.finish_draft(uuid, text)",
    "relay.take_draft()",
    "relay.prune_drafts()",
)


def upgrade() -> None:
    # One row per accepted `draft N`, deleted in the transaction that records its answer as
    # sent. Unlogged, so the text stays out of the write-ahead log. A database crash empties the
    # table, which loses a draft and cannot repeat one.
    # It also resets every sequence of the table, so a request needs a key that never returns:
    # a late reply must not land in a newer request about another conversation.
    op.execute("""
        CREATE UNLOGGED TABLE relay.drafts (
            id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            created_at       timestamptz NOT NULL DEFAULT clock_timestamp(),
            item_id          uuid NOT NULL,
            item_ref         bigint NOT NULL,
            conversation_id  uuid NOT NULL,
            scope_xid        text NOT NULL,
            version          text NOT NULL,
            expires_at       timestamptz NOT NULL,
            done             boolean NOT NULL DEFAULT false,
            body             text CHECK (char_length(body) BETWEEN 1 AND 1000),
            CHECK (done OR body IS NULL)
        )
    """)
    # Whether the request still stands: the conversation row and the item with every message
    # behind it are as they were. The row version changes when consent is withdrawn, even if it
    # is given again. The item version covers status, edits, erasures and expired bodies.
    op.execute("""
        CREATE FUNCTION relay.draft_current(draft relay.drafts) RETURNS boolean
        LANGUAGE sql STABLE SET search_path = pg_catalog AS $$
            SELECT draft.expires_at > clock_timestamp() AND EXISTS (
                SELECT 1 FROM crm.items item
                  JOIN ingest.conversations conversation
                    ON conversation.id = item.conversation_id
                 WHERE item.id = draft.item_id AND conversation.id = draft.conversation_id
                   AND conversation.enabled AND conversation.xmin::text = draft.scope_xid
                   AND crm.relay_item_version(item.id) = draft.version
            )
        $$
    """)
    # Called after crm.relay_lock_item in the same transaction, which holds off any change.
    # False means that there is no text left to write from.
    op.execute("""
        CREATE FUNCTION relay.request_draft(chosen_ref bigint) RETURNS boolean
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
        BEGIN
            INSERT INTO relay.drafts
                (item_id, item_ref, conversation_id, scope_xid, version, expires_at)
            SELECT item.id, item.ref, conversation.id, conversation.xmin::text,
                   crm.relay_item_version(item.id), clock_timestamp() + interval '5 minutes'
              FROM crm.items item
              JOIN ingest.conversations conversation ON conversation.id = item.conversation_id
             WHERE item.ref = chosen_ref AND conversation.enabled
               AND item.status IN ('open', 'snoozed') AND NOT item.source_redacted
               AND EXISTS (SELECT 1 FROM crm.item_sources link WHERE link.item_id = item.id)
               AND NOT EXISTS (
                   SELECT 1 FROM crm.item_sources link
                     LEFT JOIN ingest.messages message ON message.id = link.message_id
                      AND message.conversation_id = conversation.id
                    WHERE link.item_id = item.id AND message.body_enc IS NULL
               )
               AND NOT EXISTS (
                   SELECT 1 FROM crm.item_source_privacy link
                     LEFT JOIN ingest.messages message ON message.id = link.message_id
                      AND message.conversation_id = conversation.id
                    WHERE link.item_id = item.id
                      AND (message.id IS NULL OR message.erased_reason = 'remote')
               );
            RETURN FOUND;
        END;
        $$
    """)
    # What the worker still has to write, with the newest messages the item cites.
    op.execute("""
        CREATE FUNCTION relay.waiting_drafts()
        RETURNS TABLE (id uuid, conversation_id uuid, kind text, sources uuid[])
        LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog AS $$
            SELECT draft.id, draft.conversation_id, item.kind, ARRAY(
                       SELECT message.id FROM crm.item_sources link
                         JOIN ingest.messages message ON message.id = link.message_id
                        WHERE link.item_id = item.id
                        ORDER BY message.sent_ts_ms DESC, message.id DESC LIMIT 10)
              FROM relay.drafts draft JOIN crm.items item ON item.id = draft.item_id
             WHERE NOT draft.done AND relay.draft_current(draft)
             ORDER BY draft.created_at, draft.id LIMIT 20
        $$
    """)
    # Store the text once, or none if the request no longer stands or nothing was written. The
    # conversation lock comes first, in the order ingest uses, and holds off edits and erasures.
    # A request that is gone, such as after a database crash, is left alone.
    op.execute("""
        CREATE FUNCTION relay.finish_draft(draft_id uuid, reply text) RETURNS void
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
        DECLARE
            chosen record;
        BEGIN
            IF current_setting('transaction_isolation') <> 'read committed' THEN
                RAISE EXCEPTION 'Invalid draft write' USING ERRCODE = '22023';
            END IF;
            SELECT draft.conversation_id, draft.item_id INTO chosen
              FROM relay.drafts draft WHERE draft.id = draft_id;
            IF NOT FOUND THEN
                RETURN;
            END IF;
            PERFORM 1 FROM ingest.conversations conversation
             WHERE conversation.id = chosen.conversation_id FOR SHARE;
            PERFORM 1 FROM crm.items item WHERE item.id = chosen.item_id FOR SHARE;
            UPDATE relay.drafts draft
               SET done = true, body = CASE WHEN relay.draft_current(draft) THEN reply END
             WHERE draft.id = draft_id AND NOT draft.done;
        END;
        $$
    """)
    # Remove one answered request and return it, under the same locks. The relay records the
    # message it is about to send in the same transaction. No reply means that there is no draft:
    # none was written, or the item, its messages, consent or the time ran out meanwhile.
    op.execute("""
        CREATE FUNCTION relay.take_draft()
        RETURNS TABLE (ref bigint, channel text, version text, reply text)
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
        DECLARE
            chosen record;
        BEGIN
            IF current_setting('transaction_isolation') <> 'read committed' THEN
                RAISE EXCEPTION 'Invalid draft read' USING ERRCODE = '22023';
            END IF;
            SELECT draft.id, draft.conversation_id, draft.item_id INTO chosen
              FROM relay.drafts draft WHERE draft.done OR NOT relay.draft_current(draft)
             ORDER BY draft.created_at, draft.id LIMIT 1;
            IF NOT FOUND THEN
                RETURN;
            END IF;
            PERFORM 1 FROM ingest.conversations conversation
             WHERE conversation.id = chosen.conversation_id FOR SHARE;
            PERFORM 1 FROM crm.items item WHERE item.id = chosen.item_id FOR SHARE;
            RETURN QUERY DELETE FROM relay.drafts draft WHERE draft.id = chosen.id
                RETURNING draft.item_ref,
                    (SELECT item.channel FROM crm.items item WHERE item.id = draft.item_id),
                    draft.version, CASE WHEN relay.draft_current(draft) THEN draft.body END;
        END;
        $$
    """)
    # Runs whether or not drafts are on, so no text outlives a stopped relay. The empty row stays
    # a little longer, so that a running relay can still say that there is no draft.
    #
    # UPDATE and DELETE leave the old text in the table's file, also after a normal send. So a
    # table that holds anything is written anew, with only the rows that are left, and its old
    # file goes. That needs the table alone. It never waits for it, because commands would queue
    # behind the wait: if the table is in use, the next run does it.
    op.execute("""
        CREATE FUNCTION relay.prune_drafts() RETURNS integer
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
        DECLARE
            removed integer;
            cleared integer;
            kept relay.drafts[];
        BEGIN
            DELETE FROM relay.drafts draft
             WHERE draft.expires_at <= clock_timestamp() - interval '1 minute';
            GET DIAGNOSTICS removed = ROW_COUNT;
            UPDATE relay.drafts draft SET body = NULL
             WHERE draft.body IS NOT NULL AND NOT relay.draft_current(draft);
            GET DIAGNOSTICS cleared = ROW_COUNT;
            IF pg_relation_size('relay.drafts') > 0 THEN
                BEGIN
                    LOCK TABLE relay.drafts IN ACCESS EXCLUSIVE MODE NOWAIT;
                    SELECT array_agg(draft) INTO kept FROM relay.drafts draft;
                    TRUNCATE relay.drafts;
                    INSERT INTO relay.drafts SELECT draft.* FROM unnest(kept) draft;
                EXCEPTION WHEN lock_not_available THEN
                    NULL;
                END;
            END IF;
            RETURN removed + cleared;
        END;
        $$
    """)
    for signature in SIGNATURES:
        op.execute(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC")


def downgrade() -> None:
    raise RuntimeError("Revision 0027 needs a forward fix to preserve draft access rules")
