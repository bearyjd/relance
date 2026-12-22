"""Let the browser import WhatsApp history through two scoped functions."""

from alembic import op

revision = "0016"
down_revision = "0015"


def upgrade() -> None:
    # The owner's answers, so that a later import can be checked against them.
    op.execute("""
        ALTER TABLE ingest.import_runs
            ADD COLUMN owner_name text,
            ADD COLUMN date_order text CHECK (date_order IN ('dmy', 'mdy'))
    """)
    # Identities are scoped to one conversation. An export has only display names, and the same
    # name in two chats can be two people, so joining them is left to an explicit merge.
    # An existing identity under the owner's name is returned too: the caller refuses it.
    op.execute("""
        CREATE FUNCTION ingest.web_import_senders(scope uuid, owner_label text, labels text[])
        RETURNS TABLE (label text, identity_id uuid)
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
        DECLARE
            contact_key uuid;
        BEGIN
            PERFORM 1 FROM ingest.conversations conversation
             WHERE conversation.id = scope AND conversation.channel = 'whatsapp'
               AND conversation.enabled FOR UPDATE;
            IF NOT FOUND OR cardinality(labels) > 2000 THEN
                RAISE EXCEPTION 'Import refused' USING ERRCODE = '22023';
            END IF;
            FOREACH label IN ARRAY labels LOOP
                IF label = '' OR char_length(label) > 128 OR label = owner_label THEN
                    RAISE EXCEPTION 'Import refused' USING ERRCODE = '22023';
                END IF;
                SELECT identity.id INTO identity_id FROM ingest.identities identity
                 WHERE identity.channel = 'whatsapp' AND identity.kind = 'wa_name'
                   AND identity.value = scope::text || ':' || label;
                IF NOT FOUND THEN
                    INSERT INTO ingest.contacts (display_name) VALUES (label)
                        RETURNING id INTO contact_key;
                    INSERT INTO ingest.identities (contact_id, channel, kind, value)
                        VALUES (contact_key, 'whatsapp', 'wa_name', scope::text || ':' || label)
                        RETURNING id INTO identity_id;
                END IF;
                RETURN NEXT;
            END LOOP;
            RETURN QUERY SELECT owner_label, identity.id FROM ingest.identities identity
             WHERE identity.channel = 'whatsapp' AND identity.kind = 'wa_name'
               AND identity.value = scope::text || ':' || owner_label;
        END;
        $$
    """)
    op.execute("REVOKE ALL ON FUNCTION ingest.web_import_senders(uuid, text, text[]) FROM PUBLIC")
    # A null author is the owner. A null body is a message the export shows as deleted.
    # Events come last: their lock also holds up Signal ingest until this commits.
    op.execute("""
        CREATE FUNCTION ingest.web_import_messages(
            scope uuid, digest text, owner_label text, read_as text, skipped_count integer,
            message_ids uuid[], authors uuid[], stamps bigint[], ordinals integer[],
            kinds text[], bodies bytea[], body_key_version integer, erased_ids uuid[]
        ) RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
        DECLARE
            gone uuid[];
        BEGIN
            PERFORM 1 FROM ingest.conversations conversation
             WHERE conversation.id = scope AND conversation.channel = 'whatsapp'
               AND conversation.enabled FOR UPDATE;
            IF NOT FOUND OR EXISTS (
                SELECT 1 FROM unnest(authors) AS used(author)
                 WHERE used.author IS NOT NULL AND NOT EXISTS (
                    SELECT 1 FROM ingest.identities identity
                     WHERE identity.id = used.author AND identity.channel = 'whatsapp'
                       AND starts_with(identity.value, scope::text || ':'))
            ) THEN
                RAISE EXCEPTION 'Import refused' USING ERRCODE = '22023';
            END IF;
            INSERT INTO ingest.messages (
                id, conversation_id, channel, from_me, author_identity_id, author_key,
                sent_ts_ms, sent_at, dedupe_ordinal, kind, body_enc, key_version,
                erased_at, erased_reason, writer_revision)
            SELECT entry.id, scope, 'whatsapp', entry.author IS NULL, entry.author,
                   COALESCE(entry.author::text, 'me'), entry.stamp,
                   to_timestamp(entry.stamp / 1000.0), entry.ordinal, entry.kind, entry.body,
                   body_key_version,
                   CASE WHEN entry.body IS NULL THEN now() END,
                   CASE WHEN entry.body IS NULL THEN 'remote' END, 4
              FROM unnest(message_ids, authors, stamps, ordinals, kinds, bodies)
                   AS entry(id, author, stamp, ordinal, kind, body);
            WITH changed AS (
                UPDATE ingest.messages message
                   SET body_enc = NULL, erased_at = now(), erased_reason = 'remote',
                       quote_author_key = NULL, quote_ts_ms = NULL
                 WHERE message.conversation_id = scope AND message.id = ANY(erased_ids)
                   AND message.erased_at IS NULL
                RETURNING message.id
            ) SELECT COALESCE(array_agg(changed.id), '{}') INTO gone FROM changed;
            DELETE FROM ingest.attachments WHERE message_id = ANY(gone);
            DELETE FROM ingest.reactions WHERE message_id = ANY(gone);
            INSERT INTO ingest.import_runs (
                conversation_id, file_sha256, added, skipped, owner_name, date_order)
            SELECT scope, digest, count(entry.body), skipped_count, owner_label, read_as
              FROM unnest(bodies) AS entry(body);
            PERFORM pg_advisory_xact_lock(72, 2);
            INSERT INTO ingest.events (type, conversation_id, message_id)
            SELECT 'message.erased', scope, erased.id FROM unnest(gone) AS erased(id);
            INSERT INTO ingest.events (type, conversation_id, message_id)
            SELECT 'message.created', scope, entry.id
              FROM unnest(message_ids, bodies) WITH ORDINALITY AS entry(id, body, place)
             WHERE entry.body IS NOT NULL ORDER BY entry.place;
        END;
        $$
    """)
    op.execute(
        "REVOKE ALL ON FUNCTION ingest.web_import_messages(uuid, text, text, text, integer, "
        "uuid[], uuid[], bigint[], integer[], text[], bytea[], integer, uuid[]) FROM PUBLIC"
    )


def downgrade() -> None:
    raise RuntimeError("Revision 0016 needs a forward fix to preserve imported history")
