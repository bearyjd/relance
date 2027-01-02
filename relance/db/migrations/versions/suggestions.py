"""Suggest a message to one person: `write N` from Note to Self, or a button on their page.

`relay.suggestions` works as `relay.drafts` does: one row per request, unlogged, deleted as its
answer is recorded as sent. It names a person and their direct chat, never a recipient: the answer
only ever goes to Note to Self. A purge deletes the row. A merge, an undo, a disabled chat and an
edited or erased message end the request without text.

`core.model_switch` says whether the worker writes suggestions. The worker records it, as only its
settings say so, and no request is queued while it is off.
"""

from alembic import op
from sqlalchemy import text

revision = "0041"
down_revision = "0040"

SIGNATURES = (
    "core.record_model_switch(boolean)",
    "relay.suggestion_version(uuid[])",
    "relay.suggestion_current(relay.suggestions)",
    "relay.request_suggestion(uuid)",
    "relay.relay_request_suggestion(bigint)",
    "crm.web_request_suggestion(uuid)",
    "relay.waiting_suggestions()",
    "relay.finish_suggestion(uuid, text)",
    "relay.refuse_suggestion(uuid)",
    "relay.take_suggestion()",
)
REQUEST = "core.web_request_purge(text, uuid, text)"
ADVANCE = "core.advance_purge(integer)"


def _before(signature: str, anchor: str, addition: str) -> None:
    """Add a statement before an existing one, which keeps the function's owner and grants."""
    query = text("SELECT pg_get_functiondef(CAST(:signature AS regprocedure))")
    definition = op.get_bind().execute(query, {"signature": signature}).scalar_one()
    if definition.count(anchor) != 1:
        raise RuntimeError(f"Unexpected definition of {signature}")
    op.execute(definition.replace(anchor, addition + anchor))


def upgrade() -> None:
    op.execute("""
        CREATE TABLE core.model_switch (
            id     boolean PRIMARY KEY DEFAULT true CHECK (id),
            is_on  boolean NOT NULL DEFAULT false
        )
    """)
    op.execute("INSERT INTO core.model_switch DEFAULT VALUES")
    op.execute("""
        CREATE FUNCTION core.record_model_switch(writes boolean) RETURNS void
        LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
            UPDATE core.model_switch SET is_on = writes WHERE is_on IS DISTINCT FROM writes
        $$
    """)
    op.execute("""
        CREATE UNLOGGED TABLE relay.suggestions (
            id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            created_at       timestamptz NOT NULL DEFAULT clock_timestamp(),
            contact_id       uuid NOT NULL UNIQUE,
            conversation_id  uuid NOT NULL,
            identities       uuid[] NOT NULL,
            sources          uuid[] NOT NULL,
            reply_owed       boolean NOT NULL,
            quiet_days       integer NOT NULL,
            scope_xid        text NOT NULL,
            version          text NOT NULL,
            expires_at       timestamptz NOT NULL,
            done             boolean NOT NULL DEFAULT false,
            over_budget      boolean NOT NULL DEFAULT false,
            body             text CHECK (char_length(body) BETWEEN 1 AND 1000),
            CHECK (done OR body IS NULL),
            CHECK (NOT over_budget OR (done AND body IS NULL))
        )
    """)
    # Changes when a message behind a request is edited, erased or gone.
    op.execute("""
        CREATE FUNCTION relay.suggestion_version(sources uuid[]) RETURNS text
        LANGUAGE sql STABLE SET search_path = pg_catalog, pg_temp AS $$
            SELECT md5(COALESCE(string_agg(concat_ws(':', message.id, message.body_enc IS NOT NULL,
                       extract(epoch FROM message.edited_at), message.erased_reason), ','
                       ORDER BY message.id), ''))
              FROM ingest.messages message WHERE message.id = ANY(sources)
        $$
    """)
    op.execute("""
        CREATE FUNCTION relay.suggestion_current(asked relay.suggestions) RETURNS boolean
        LANGUAGE sql STABLE SET search_path = pg_catalog, pg_temp AS $$
            SELECT asked.expires_at > clock_timestamp()
               AND EXISTS (SELECT 1 FROM ingest.conversations chat
                            WHERE chat.id = asked.conversation_id AND chat.enabled
                              AND chat.type = 'direct' AND chat.xmin::text = asked.scope_xid)
               AND NOT EXISTS (SELECT 1 FROM core.purges purge
                                WHERE asked.contact_id = ANY(purge.contact_ids))
               -- A merge or its undo moves identities.
               AND asked.identities = ARRAY(SELECT identity.id FROM ingest.identities identity
                                             WHERE identity.contact_id = asked.contact_id
                                             ORDER BY identity.id)
               AND asked.version = relay.suggestion_version(asked.sources)
        $$
    """)
    # Their enabled direct chat with the newest message, and its newest readable messages.
    op.execute("""
        CREATE FUNCTION relay.request_suggestion(contact_key uuid) RETURNS text
        LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
        DECLARE
            chat record;
            chosen uuid[];
        BEGIN
            IF NOT (SELECT switch.is_on FROM core.model_switch switch) THEN
                RETURN 'off';
            END IF;
            -- As a purge request locks it, so neither passes the other.
            PERFORM ingest.web_lock_contacts(ARRAY[contact_key]);
            IF NOT EXISTS (SELECT 1 FROM ingest.contacts
                            WHERE id = contact_key AND display_name <> '')
               OR EXISTS (SELECT 1 FROM core.purges purge
                           WHERE contact_key = ANY(purge.contact_ids)) THEN
                RETURN 'unknown';
            END IF;
            SELECT conversation.id, latest.at INTO chat
              FROM ingest.web_person_chats(contact_key) found
              JOIN ingest.conversations conversation ON conversation.id = found.conversation_id
               AND conversation.type = 'direct' AND conversation.enabled
             CROSS JOIN LATERAL (
                   SELECT max(least(message.sent_at, message.stored_at)) AS at
                     FROM ingest.messages message
                    WHERE message.conversation_id = conversation.id
                      AND message.erased_reason IS DISTINCT FROM 'remote'
             ) latest
             WHERE latest.at IS NOT NULL
             ORDER BY latest.at DESC, conversation.id LIMIT 1;
            IF NOT FOUND THEN
                RETURN 'no_chat';
            END IF;
            PERFORM 1 FROM ingest.conversations conversation
             WHERE conversation.id = chat.id FOR SHARE;
            chosen := ARRAY(
                SELECT message.id FROM ingest.messages message
                  LEFT JOIN ingest.identities author ON author.id = message.author_identity_id
                 WHERE message.conversation_id = chat.id AND message.kind = 'text'
                   AND message.body_enc IS NOT NULL AND message.erased_reason IS NULL
                   AND (message.from_me OR author.contact_id = contact_key)
                 ORDER BY message.sent_ts_ms DESC, message.id DESC LIMIT 12);
            INSERT INTO relay.suggestions
                (contact_id, conversation_id, identities, sources, reply_owed, quiet_days,
                 scope_xid, version, expires_at)
            SELECT contact_key, conversation.id,
                   ARRAY(SELECT identity.id FROM ingest.identities identity
                          WHERE identity.contact_id = contact_key ORDER BY identity.id),
                   chosen,
                   EXISTS (SELECT 1 FROM crm.follow_people() listed
                            WHERE listed.contact_id = contact_key
                              AND listed.waiting_since IS NOT NULL),
                   greatest(0, floor(extract(epoch FROM clock_timestamp() - chat.at) / 86400)),
                   conversation.xmin::text, relay.suggestion_version(chosen),
                   clock_timestamp() + interval '5 minutes'
              FROM ingest.conversations conversation WHERE conversation.id = chat.id
            ON CONFLICT (contact_id) DO NOTHING;
            RETURN CASE WHEN FOUND THEN 'requested' ELSE 'pending' END;
        END;
        $$
    """)
    # `write N`, for the number a follow-up list showed.
    op.execute("""
        CREATE FUNCTION relay.relay_request_suggestion(person bigint)
        RETURNS TABLE (code text, name text)
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
        DECLARE
            key uuid;
            shown text;
        BEGIN
            SELECT kept.contact_id INTO key FROM crm.follow_ups kept WHERE kept.ref = person;
            SELECT contact.display_name INTO shown FROM ingest.contacts contact
             WHERE contact.id = key;
            -- A record merged away is in no follow-up list, so its number names nobody.
            IF shown IS NULL OR (
                EXISTS (SELECT 1 FROM ingest.merge_log log
                         WHERE log.source_contact_id = key AND log.undone_at IS NULL)
                AND NOT EXISTS (SELECT 1 FROM ingest.identities identity
                                 WHERE identity.contact_id = key)
            ) THEN
                RETURN QUERY SELECT 'unknown'::text, ''::text;
                RETURN;
            END IF;
            RETURN QUERY SELECT relay.request_suggestion(key), shown;
        END;
        $$
    """)
    op.execute("""
        CREATE FUNCTION crm.web_request_suggestion(contact_key uuid) RETURNS text
        LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
            SELECT relay.request_suggestion(contact_key)
        $$
    """)
    # The owner's own words about the person go to the worker only.
    op.execute("""
        CREATE FUNCTION relay.waiting_suggestions()
        RETURNS TABLE (id uuid, conversation_id uuid, sources uuid[], reply_owed boolean,
                       quiet_days integer, met text, they_help text, i_help text)
        LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
            SELECT asked.id, asked.conversation_id, asked.sources, asked.reply_owed,
                   asked.quiet_days, COALESCE(profile.met, ''), COALESCE(profile.they_help, ''),
                   COALESCE(profile.i_help, '')
              FROM relay.suggestions asked
              LEFT JOIN LATERAL crm.shown_profile(asked.contact_id) profile ON true
             WHERE NOT asked.done AND relay.suggestion_current(asked)
             ORDER BY asked.created_at, asked.id LIMIT 20
        $$
    """)
    op.execute("""
        CREATE FUNCTION relay.finish_suggestion(request_id uuid, reply text) RETURNS void
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
        BEGIN
            IF current_setting('transaction_isolation') <> 'read committed' THEN
                RAISE EXCEPTION 'Invalid suggestion write' USING ERRCODE = '22023';
            END IF;
            PERFORM 1 FROM ingest.conversations chat
             WHERE chat.id = (SELECT asked.conversation_id FROM relay.suggestions asked
                               WHERE asked.id = request_id)
               FOR SHARE;
            UPDATE relay.suggestions asked
               SET done = true,
                   body = CASE WHEN relay.suggestion_current(asked) THEN reply END
             WHERE asked.id = request_id AND NOT asked.done;
        END;
        $$
    """)
    op.execute("""
        CREATE FUNCTION relay.refuse_suggestion(request_id uuid) RETURNS void
        LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
            UPDATE relay.suggestions asked SET done = true, over_budget = true
             WHERE asked.id = request_id AND NOT asked.done
        $$
    """)
    op.execute("""
        CREATE FUNCTION relay.take_suggestion()
        RETURNS TABLE (name text, channel text, reply text, over_budget boolean)
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
        DECLARE
            chosen record;
        BEGIN
            IF current_setting('transaction_isolation') <> 'read committed' THEN
                RAISE EXCEPTION 'Invalid suggestion read' USING ERRCODE = '22023';
            END IF;
            SELECT asked.id, asked.conversation_id INTO chosen
              FROM relay.suggestions asked
             WHERE asked.done OR NOT relay.suggestion_current(asked)
             ORDER BY asked.created_at, asked.id LIMIT 1;
            IF NOT FOUND THEN
                RETURN;
            END IF;
            PERFORM 1 FROM ingest.conversations chat
             WHERE chat.id = chosen.conversation_id FOR SHARE;
            RETURN QUERY DELETE FROM relay.suggestions asked WHERE asked.id = chosen.id
                RETURNING
                    COALESCE((SELECT contact.display_name FROM ingest.contacts contact
                               WHERE contact.id = asked.contact_id), ''),
                    (SELECT chat.channel FROM ingest.conversations chat
                      WHERE chat.id = asked.conversation_id),
                    CASE WHEN relay.suggestion_current(asked) THEN asked.body END,
                    asked.over_budget;
        END;
        $$
    """)
    # The cleanup of drafts now erases suggestions too, each table as 0027 describes.
    op.execute("""
        CREATE OR REPLACE FUNCTION relay.prune_drafts() RETURNS integer
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
        DECLARE
            changed integer;
            total integer := 0;
            kept relay.drafts[];
            asked relay.suggestions[];
        BEGIN
            DELETE FROM relay.drafts draft
             WHERE draft.expires_at <= clock_timestamp() - interval '1 minute';
            GET DIAGNOSTICS changed = ROW_COUNT;
            total := total + changed;
            UPDATE relay.drafts draft SET body = NULL
             WHERE draft.body IS NOT NULL AND NOT relay.draft_current(draft);
            GET DIAGNOSTICS changed = ROW_COUNT;
            total := total + changed;
            DELETE FROM relay.suggestions request
             WHERE request.expires_at <= clock_timestamp() - interval '1 minute';
            GET DIAGNOSTICS changed = ROW_COUNT;
            total := total + changed;
            UPDATE relay.suggestions request SET body = NULL
             WHERE request.body IS NOT NULL AND NOT relay.suggestion_current(request);
            GET DIAGNOSTICS changed = ROW_COUNT;
            total := total + changed;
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
            IF pg_relation_size('relay.suggestions') > 0 THEN
                BEGIN
                    LOCK TABLE relay.suggestions IN ACCESS EXCLUSIVE MODE NOWAIT;
                    SELECT array_agg(request) INTO asked FROM relay.suggestions request;
                    TRUNCATE relay.suggestions;
                    INSERT INTO relay.suggestions SELECT request.* FROM unnest(asked) request;
                EXCEPTION WHEN lock_not_available THEN
                    NULL;
                END;
            END IF;
            RETURN total;
        END;
        $$
    """)
    for signature in SIGNATURES:
        op.execute(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC")
    _before(
        REQUEST,
        "DELETE FROM ingest.signal_numbers WHERE identity_id = ANY(scope.identity_ids);",
        "DELETE FROM relay.suggestions WHERE contact_id = ANY(scope.contact_ids)\n"
        "                OR conversation_id = ANY(scope.conversation_ids);\n            ",
    )
    _before(
        ADVANCE,
        "DELETE FROM crm.follow_ups WHERE contact_id = ANY(people);",
        "DELETE FROM relay.suggestions WHERE contact_id = ANY(people);\n            ",
    )
    op.execute("""
        ALTER TABLE core.audit_log
            DROP CONSTRAINT audit_log_action,
            ADD CONSTRAINT audit_log_action CHECK (action IN (
                'login.succeeded', 'login.failed',
                'conversation.enabled', 'conversation.disabled', 'conversation.knowledge_set',
                'conversation.imported', 'conversation.purge_requested',
                'contact.merged', 'contact.merge_undone', 'contact.vip_set',
                'contact.purge_requested', 'settings.new_chats',
                'command.done', 'command.snooze', 'command.why', 'command.who', 'command.open',
                'command.digest', 'command.approve', 'command.reject', 'command.note',
                'command.find', 'command.ignore', 'command.draft', 'command.people',
                'command.skip', 'command.key', 'command.important', 'command.casual',
                'command.talked', 'command.write'))
    """)


def downgrade() -> None:
    raise RuntimeError("Revision 0041 needs a forward fix to preserve suggestion access rules")
