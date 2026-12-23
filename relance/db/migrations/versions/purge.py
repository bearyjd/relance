"""Purge a contact or a conversation in resumable steps that the worker drives."""

from alembic import op

revision = "0028"
down_revision = "0027"

SIGNATURES = (
    "core.web_purge_scope(text, uuid)",
    "core.web_request_purge(text, uuid, text)",
    "core.web_purge_contacts(integer, integer)",
    "core.advance_purge(integer)",
    "core.postpone_purge()",
)


def upgrade() -> None:
    # A purge row holds IDs only, loses them once the data is gone, and is deleted once the
    # vault has removed its files. `member_ids` are people seen in a purged conversation: they
    # go too unless something elsewhere still refers to them.
    op.execute("""
        CREATE TABLE core.purges (
            id                uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            kind              text NOT NULL CHECK (kind IN ('contact', 'conversation')),
            requested_at      timestamptz NOT NULL DEFAULT clock_timestamp(),
            conversation_ids  uuid[] NOT NULL,
            contact_ids       uuid[] NOT NULL,
            identity_ids      uuid[] NOT NULL,
            member_ids        uuid[] NOT NULL,
            cleared_at        timestamptz,
            failures          integer NOT NULL DEFAULT 0,
            retry_at          timestamptz NOT NULL DEFAULT clock_timestamp()
        )
    """)
    op.execute("""
        ALTER TABLE ingest.conversations
            ADD COLUMN purging boolean NOT NULL DEFAULT false,
            ADD CONSTRAINT purging_is_disabled CHECK (NOT (purging AND enabled))
    """)
    # Counts purge steps, so that a collector cannot record a page of events read before one.
    op.execute("ALTER TABLE core.extraction_cursor ADD COLUMN purges bigint NOT NULL DEFAULT 0")
    # The bridge reads everything since its saved position again when one room fails, and skips
    # the events it knows. A purge therefore marks the rows of its messages instead of deleting
    # them. `reads` tells which events can still come back: those linked since the position was
    # last saved. The rows of all others go when the purge steps end.
    op.execute("ALTER TABLE ingest.bridge_cursor ADD COLUMN reads bigint NOT NULL DEFAULT 0")
    op.execute("""
        ALTER TABLE ingest.bridge_events
            ADD COLUMN reads bigint NOT NULL DEFAULT 0,
            ADD COLUMN purged boolean NOT NULL DEFAULT false
    """)
    op.execute("CREATE INDEX bridge_events_purged ON ingest.bridge_events (reads) WHERE purged")
    # Each step looks rows up by message, item or author, and so do the foreign keys.
    for table, column in (
        ("ingest.messages", "author_identity_id"),
        ("ingest.attachments", "message_id"),
        ("ingest.reactions", "author_key"),
        ("ingest.identities", "contact_id"),
        ("ingest.merge_dismissals", "second_identity_id"),
        ("ingest.events", "message_id"),
        ("crm.item_events", "item_id"),
        ("crm.item_classification_sources", "message_id"),
        ("crm.corrections", "item_id"),
        ("knowledge.candidate_extracted_sources", "message_id"),
        ("knowledge.notes", "candidate_id"),
        ("knowledge.sink_deliveries", "note_id"),
    ):
        name = f"{table.split('.')[1]}_{column}_purge"
        op.execute(f"CREATE INDEX {name} ON {table} ({column})")
    # What a purge covers. A contact includes the contacts merged into it. Its one-to-one
    # conversations go whole, unless someone else wrote there too; elsewhere only what is
    # linked to the contact goes. A one-to-one conversation is the contact's if its ID says so,
    # or if the contact wrote or reacted there: the ID of a bridged room names nobody.
    # `seen` names this exact scope, for the owner's confirmation.
    op.execute("""
        CREATE FUNCTION core.web_purge_scope(target_kind text, target uuid) RETURNS TABLE (
            contact_ids uuid[], identity_ids uuid[], conversation_ids uuid[], seen text
        ) LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog AS $$
        BEGIN
            contact_ids := '{}';
            identity_ids := '{}';
            IF target_kind = 'conversation' THEN
                conversation_ids := ARRAY(
                    SELECT id FROM ingest.conversations WHERE id = target AND NOT purging);
                IF conversation_ids = '{}' THEN
                    RETURN;
                END IF;
            ELSIF target_kind = 'contact' THEN
                IF NOT EXISTS (SELECT 1 FROM ingest.contacts WHERE id = target) OR EXISTS (
                    SELECT 1 FROM core.purges purge WHERE target = ANY(purge.contact_ids)
                ) THEN
                    RETURN;
                END IF;
                contact_ids := ARRAY(
                    WITH RECURSIVE person(id) AS (
                        SELECT target
                        UNION
                        SELECT log.source_contact_id FROM ingest.merge_log log
                          JOIN person ON person.id = log.target_contact_id
                         WHERE log.undone_at IS NULL AND NOT EXISTS (
                             SELECT 1 FROM ingest.identities own
                              WHERE own.contact_id = log.source_contact_id)
                    ) SELECT person.id FROM person ORDER BY person.id);
                identity_ids := ARRAY(
                    SELECT identity.id FROM ingest.identities identity
                     WHERE identity.contact_id = ANY(contact_ids) ORDER BY identity.id);
                conversation_ids := ARRAY(
                    SELECT chat.id FROM ingest.conversations chat
                     WHERE chat.type = 'direct' AND NOT chat.purging AND (EXISTS (
                         SELECT 1 FROM ingest.identities identity
                          WHERE identity.id = ANY(identity_ids)
                            AND identity.channel = chat.channel
                            AND (identity.value = chat.external_id OR (chat.channel = 'whatsapp'
                                 AND starts_with(identity.value, chat.id::text || ':')))
                     ) OR chat.id IN (
                         SELECT message.conversation_id FROM ingest.messages message
                          WHERE message.author_identity_id = ANY(identity_ids)
                         UNION
                         SELECT message.conversation_id FROM ingest.reactions reaction
                           JOIN ingest.messages message ON message.id = reaction.message_id
                          WHERE reaction.author_key = ANY(identity_ids::text[])
                     )) AND NOT EXISTS (
                         SELECT 1 FROM ingest.messages message
                          WHERE message.conversation_id = chat.id
                            AND message.author_identity_id <> ALL(identity_ids)
                     ) ORDER BY chat.id);
            ELSE
                RETURN;
            END IF;
            seen := encode(sha256(convert_to(jsonb_build_array(
                target_kind, contact_ids, identity_ids, conversation_ids)::text, 'UTF8')), 'hex');
            RETURN NEXT;
        END;
        $$
    """)
    # Everyone the owner can purge, whatever they left and wherever: a name and nothing else. A
    # contact merged into another is purged with that one, and one being purged is not offered.
    op.execute("""
        CREATE FUNCTION core.web_purge_contacts(skipped integer, size integer) RETURNS TABLE (
            id uuid, display_name text, whatsapp boolean
        ) LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog AS $$
            SELECT contact.id, contact.display_name, EXISTS (
                       SELECT 1 FROM ingest.identities identity
                        WHERE identity.contact_id = contact.id AND identity.channel = 'whatsapp')
              FROM ingest.contacts contact
             WHERE NOT EXISTS (
                       SELECT 1 FROM core.purges purge WHERE contact.id = ANY(purge.contact_ids))
               AND (EXISTS (SELECT 1 FROM ingest.identities identity
                             WHERE identity.contact_id = contact.id)
                    OR NOT EXISTS (SELECT 1 FROM ingest.merge_log log
                                    WHERE log.source_contact_id = contact.id
                                      AND log.undone_at IS NULL))
             ORDER BY lower(contact.display_name), contact.id OFFSET skipped LIMIT size
        $$
    """)
    # Records the purge and detaches its target in one commit. From then on a message from the
    # same person or conversation is new: it cannot join the rows being purged, and enabling the
    # conversation again creates another one. The locks wait for every ingest, import, proposal
    # and decision under way. A contact can have left traces in any conversation.
    op.execute("""
        CREATE FUNCTION core.web_request_purge(target_kind text, target uuid, shown text)
        RETURNS text LANGUAGE plpgsql SECURITY DEFINER
        SET search_path = pg_catalog SET lock_timeout = '4s' AS $$
        DECLARE
            scope record;
            members uuid[] := '{}';
        BEGIN
            IF current_setting('transaction_isolation') <> 'read committed' THEN
                RAISE EXCEPTION 'A purge requires read committed isolation'
                    USING ERRCODE = '22023';
            END IF;
            SELECT * INTO scope FROM core.web_purge_scope(target_kind, target);
            IF NOT FOUND THEN
                RETURN 'gone';
            END IF;
            PERFORM 1 FROM ingest.contacts WHERE id = ANY(scope.contact_ids)
             ORDER BY id FOR UPDATE;
            PERFORM 1 FROM ingest.conversations
             WHERE target_kind = 'contact' OR id = target ORDER BY id FOR UPDATE;
            SELECT * INTO scope FROM core.web_purge_scope(target_kind, target);
            IF NOT FOUND THEN
                RETURN 'gone';
            END IF;
            IF scope.seen IS DISTINCT FROM shown THEN
                RETURN 'changed';
            END IF;
            IF target_kind = 'conversation' THEN
                members := ARRAY(
                    SELECT message.author_identity_id FROM ingest.messages message
                     WHERE message.conversation_id = target
                       AND message.author_identity_id IS NOT NULL
                    UNION
                    SELECT reaction.author_key::uuid FROM ingest.reactions reaction
                      JOIN ingest.messages message ON message.id = reaction.message_id
                     WHERE message.conversation_id = target AND reaction.author_key <> 'me');
            END IF;
            DELETE FROM ingest.tombstones gone USING ingest.identities identity
             WHERE identity.id = ANY(scope.identity_ids) AND identity.channel = 'signal'
               AND gone.author_aci = identity.value;
            DELETE FROM ingest.signal_numbers WHERE identity_id = ANY(scope.identity_ids);
            DELETE FROM ingest.merge_log
             WHERE source_contact_id = ANY(scope.contact_ids)
                OR target_contact_id = ANY(scope.contact_ids);
            UPDATE ingest.identities SET value = 'purge:' || id
             WHERE id = ANY(scope.identity_ids);
            UPDATE ingest.contacts SET display_name = '' WHERE id = ANY(scope.contact_ids);
            UPDATE ingest.conversations
               SET purging = true, enabled = false, knowledge_enabled = false,
                   external_id = 'purge:' || id, title = '', disabled_at = clock_timestamp()
             WHERE id = ANY(scope.conversation_ids);
            INSERT INTO core.purges
                (kind, conversation_ids, contact_ids, identity_ids, member_ids)
            VALUES (target_kind, scope.conversation_ids, scope.contact_ids, scope.identity_ids,
                    members);
            RETURN 'accepted';
        END;
        $$
    """)
    # One bounded step, committed by the caller. It chooses its rows by what is left, so a crash
    # between steps loses nothing. Returns whether to call again now. Locks are taken in the
    # order the other writers use: collector, contacts, conversations, then everything else.
    op.execute("""
        CREATE FUNCTION core.advance_purge(batch integer) RETURNS boolean
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
        DECLARE
            purge core.purges%ROWTYPE;
            finished uuid[];
            keys text[];
            message_keys uuid[];
            item_keys uuid[];
            candidate_keys uuid[];
            note_keys uuid[] := '{}';
            quoting uuid[] := '{}';
            used uuid[];
            gone uuid[];
            people uuid[];
        BEGIN
            IF batch IS NULL OR batch NOT BETWEEN 1 AND 1000
               OR current_setting('transaction_isolation') <> 'read committed' THEN
                RAISE EXCEPTION 'Invalid purge step' USING ERRCODE = '22023';
            END IF;
            SELECT * INTO purge FROM core.purges
             WHERE cleared_at IS NULL AND retry_at <= clock_timestamp()
             ORDER BY retry_at, id LIMIT 1 FOR UPDATE SKIP LOCKED;
            IF NOT FOUND THEN
                DELETE FROM ingest.bridge_events entry USING ingest.bridge_cursor position
                 WHERE entry.purged AND entry.reads < position.reads;
                -- Only the vault is left. A removal without a note comes from a purge.
                finished := ARRAY(SELECT id FROM core.purges WHERE cleared_at IS NOT NULL);
                IF finished = '{}' OR EXISTS (
                    SELECT 1 FROM knowledge.sink_deliveries entry
                     WHERE entry.status = 'pending' AND NOT EXISTS (
                         SELECT 1 FROM knowledge.notes note WHERE note.id = entry.note_id)
                ) THEN
                    RETURN false;
                END IF;
                DELETE FROM knowledge.sink_deliveries entry
                 WHERE entry.status <> 'pending' AND NOT EXISTS (
                     SELECT 1 FROM knowledge.notes note WHERE note.id = entry.note_id);
                DELETE FROM core.purges WHERE id = ANY(finished);
                RETURN false;
            END IF;

            IF purge.failures > 0 THEN
                UPDATE core.purges SET failures = 0 WHERE id = purge.id;
            END IF;
            PERFORM 1 FROM core.extraction_cursor FOR UPDATE;
            PERFORM 1 FROM ingest.contacts contact
             WHERE contact.id = ANY(purge.contact_ids) OR contact.id IN (
                 SELECT identity.contact_id FROM ingest.identities identity
                  WHERE identity.id = ANY(purge.member_ids))
             ORDER BY contact.id FOR UPDATE;
            PERFORM 1 FROM ingest.conversations
             WHERE purge.kind = 'contact' OR id = ANY(purge.conversation_ids)
             ORDER BY id FOR UPDATE;

            -- Derived rows go together with the messages behind them, while the link exists.
            message_keys := ARRAY(
                SELECT id FROM ingest.messages
                 WHERE conversation_id = ANY(purge.conversation_ids)
                    OR author_identity_id = ANY(purge.identity_ids) LIMIT batch);
            IF message_keys <> '{}' THEN
                item_keys := ARRAY(
                    SELECT item_id FROM crm.item_source_privacy WHERE message_id = ANY(message_keys)
                    UNION
                    SELECT item_id FROM crm.item_classification_sources
                     WHERE message_id = ANY(message_keys));
                candidate_keys := ARRAY(
                    SELECT DISTINCT candidate_id FROM knowledge.candidate_source_privacy
                     WHERE message_id = ANY(message_keys));
            ELSE
                item_keys := ARRAY(
                    SELECT id FROM crm.items WHERE conversation_id = ANY(purge.conversation_ids)
                        OR identity_id = ANY(purge.identity_ids) LIMIT batch);
                candidate_keys := ARRAY(
                    SELECT id FROM knowledge.candidates
                     WHERE conversation_id = ANY(purge.conversation_ids)
                        OR identity_id = ANY(purge.identity_ids) LIMIT batch);
                note_keys := ARRAY(
                    SELECT id FROM knowledge.notes
                     WHERE conversation_id = ANY(purge.conversation_ids)
                        OR contact_id = ANY(purge.contact_ids) LIMIT batch);
            END IF;

            note_keys := ARRAY(SELECT id FROM knowledge.notes
                            WHERE id = ANY(note_keys) OR candidate_id = ANY(candidate_keys));
            -- Even an unfinished upsert can have left a file behind.
            INSERT INTO knowledge.sink_deliveries (note_id, sink, op)
            SELECT DISTINCT entry.note_id, 'vault', 'retract' FROM knowledge.sink_deliveries entry
             WHERE entry.note_id = ANY(note_keys) AND entry.sink = 'vault' AND NOT EXISTS (
                 SELECT 1 FROM knowledge.sink_deliveries removal
                  WHERE removal.note_id = entry.note_id AND removal.sink = 'vault'
                    AND removal.op = 'retract' AND removal.status = 'pending');
            DELETE FROM knowledge.sink_deliveries
             WHERE note_id = ANY(note_keys)
               AND NOT (sink = 'vault' AND op = 'retract' AND status = 'pending');
            DELETE FROM knowledge.notes WHERE id = ANY(note_keys);
            DELETE FROM knowledge.candidates WHERE id = ANY(candidate_keys);
            DELETE FROM crm.corrections correction
             WHERE correction.conversation_id = ANY(purge.conversation_ids)
                OR correction.identity_id = ANY(purge.identity_ids)
                OR correction.source_message_ids && message_keys
                OR correction.id IN (SELECT correction_id FROM crm.correction_sources
                                      WHERE message_id = ANY(message_keys));
            DELETE FROM relay.drafts WHERE item_id = ANY(item_keys);
            DELETE FROM crm.items WHERE id = ANY(item_keys);
            IF message_keys <> '{}' THEN
                -- Other people's items and candidates also list the messages of a later pass
                -- that added nothing to them. Those rows go, and the item or candidate stays.
                DELETE FROM crm.item_extracted_sources WHERE message_id = ANY(message_keys);
                DELETE FROM knowledge.candidate_extracted_sources
                 WHERE message_id = ANY(message_keys);
                DELETE FROM core.extraction_pending WHERE message_id = ANY(message_keys);
                DELETE FROM ingest.events WHERE message_id = ANY(message_keys);
                UPDATE ingest.bridge_events SET message_id = NULL, purged = true
                 WHERE message_id = ANY(message_keys)
                   AND conversation_id <> ALL(purge.conversation_ids);
                DELETE FROM ingest.messages WHERE id = ANY(message_keys);
                UPDATE core.extraction_cursor SET purges = purges + 1;
                RETURN true;
            END IF;

            -- Other people's replies stay, without saying whom they quoted. Every recorded
            -- revision loses the quote too, so that their items and notes stay current. The mark
            -- keeps such a reply from passing for one that quoted nothing, as after an erasure.
            keys := purge.identity_ids::text[];
            quoting := ARRAY(SELECT id FROM ingest.messages
                              WHERE quote_author_key = ANY(keys) LIMIT batch);
            IF quoting <> '{}' THEN
                UPDATE knowledge.candidate_offers
                   SET quote_digest = knowledge.quote_digest(NULL, NULL)
                 WHERE message_id = ANY(quoting) AND quote_digest IS NOT NULL;
                UPDATE knowledge.candidate_sources
                   SET source_quote_author_key = NULL, source_quote_ts_ms = NULL
                 WHERE message_id = ANY(quoting);
                UPDATE knowledge.candidate_dependencies
                   SET source_quote_author_key = NULL, source_quote_ts_ms = NULL
                 WHERE message_id = ANY(quoting);
                UPDATE crm.item_classification_sources
                   SET quote_author_key = NULL, quote_ts_ms = NULL
                 WHERE message_id = ANY(quoting);
                UPDATE crm.correction_sources
                   SET quote_author_key = NULL, quote_ts_ms = NULL
                 WHERE message_id = ANY(quoting);
                UPDATE ingest.messages
                   SET quote_author_key = NULL, quote_ts_ms = NULL, quote_lost = true
                 WHERE id = ANY(quoting);
            END IF;
            IF quoting <> '{}' OR item_keys <> '{}' OR candidate_keys <> '{}'
               OR note_keys <> '{}' THEN
                RETURN true;
            END IF;

            DELETE FROM ingest.reactions WHERE author_key = ANY(keys);
            DELETE FROM core.extraction_pending
             WHERE conversation_id = ANY(purge.conversation_ids);
            DELETE FROM ingest.events WHERE conversation_id = ANY(purge.conversation_ids);
            DELETE FROM ingest.conversations WHERE id = ANY(purge.conversation_ids);
            UPDATE core.extraction_cursor SET purges = purges + 1;

            -- Ingest holds an identity row until the message or reaction it wrote is committed.
            PERFORM 1 FROM ingest.identities
             WHERE id = ANY(purge.identity_ids) OR id = ANY(purge.member_ids)
             ORDER BY id FOR UPDATE;
            -- Each table is read once for all members. A test per member costs members times
            -- rows, which a large group turns into a step that can never finish.
            used := ARRAY(
                SELECT author_identity_id FROM ingest.messages
                 WHERE author_identity_id = ANY(purge.member_ids)
                UNION
                SELECT author_key::uuid FROM ingest.reactions
                 WHERE author_key = ANY(purge.member_ids::text[])
                UNION
                SELECT identity_id FROM crm.items WHERE identity_id = ANY(purge.member_ids)
                UNION
                SELECT identity_id FROM knowledge.candidates
                 WHERE identity_id = ANY(purge.member_ids));
            gone := ARRAY(
                SELECT id FROM ingest.identities
                 WHERE id = ANY(purge.identity_ids)
                    OR (id = ANY(purge.member_ids) AND id <> ALL(used)));
            people := purge.contact_ids || ARRAY(
                SELECT contact_id FROM ingest.identities WHERE id = ANY(gone)
                UNION
                SELECT unnest(ARRAY[source_contact_id, target_contact_id])
                  FROM ingest.merge_log WHERE moved_identity_ids && gone);
            DELETE FROM ingest.identities WHERE id = ANY(gone);
            UPDATE ingest.merge_log SET moved_identity_ids = ARRAY(
                SELECT moved.id FROM unnest(moved_identity_ids) WITH ORDINALITY AS moved(id, place)
                 WHERE moved.id <> ALL(gone) ORDER BY moved.place)
             WHERE moved_identity_ids && gone;
            DELETE FROM ingest.merge_log
             WHERE moved_identity_ids = '{}' AND source_contact_id = ANY(people);
            -- A contact stays while it has an identity, a note, or a merge that can be undone.
            used := ARRAY(
                SELECT contact_id FROM ingest.identities WHERE contact_id = ANY(people)
                UNION
                SELECT contact_id FROM knowledge.notes WHERE contact_id = ANY(people)
                UNION
                SELECT source_contact_id FROM ingest.merge_log
                 WHERE source_contact_id = ANY(people) AND undone_at IS NULL);
            people := ARRAY(
                SELECT id FROM ingest.contacts WHERE id = ANY(people) AND id <> ALL(used));
            DELETE FROM ingest.merge_log
             WHERE source_contact_id = ANY(people) OR target_contact_id = ANY(people);
            DELETE FROM crm.contact_prefs WHERE contact_id = ANY(people);
            DELETE FROM ingest.events WHERE contact_id = ANY(people);
            DELETE FROM ingest.contacts WHERE id = ANY(people);

            -- The relay claims highlights under this lock. Only purges delete items and
            -- candidates, so a number without a row belonged to one.
            PERFORM pg_advisory_xact_lock(72, 3);
            DELETE FROM relay.outbound_refs link
             WHERE (link.ref_type = 'item' AND NOT EXISTS (
                        SELECT 1 FROM crm.items WHERE ref = link.ref))
                OR (link.ref_type = 'candidate' AND NOT EXISTS (
                        SELECT 1 FROM knowledge.candidates WHERE ref = link.ref));
            -- Keys are `12`, `12@time`, or the local date of an occurrence, which stays.
            DELETE FROM relay.highlights told
             WHERE told.key ~ '^[0-9]+(@.*)?$' AND CASE told.kind
                 WHEN 'candidates' THEN NOT EXISTS (
                     SELECT 1 FROM knowledge.candidates
                      WHERE ref::text = split_part(told.key, '@', 1))
                 ELSE NOT EXISTS (
                     SELECT 1 FROM crm.items WHERE ref::text = split_part(told.key, '@', 1))
             END;
            UPDATE core.purges
               SET cleared_at = clock_timestamp(), conversation_ids = '{}', contact_ids = '{}',
                   identity_ids = '{}', member_ids = '{}'
             WHERE id = purge.id;
            RETURN true;
        END;
        $$
    """)
    # The worker calls this after a step failed and rolled back. The purge waits, longer each
    # time, so that the others go on. Ordering by retry_at makes this the one that just failed.
    op.execute("""
        CREATE FUNCTION core.postpone_purge() RETURNS void
        LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog AS $$
            UPDATE core.purges
               SET failures = failures + 1,
                   retry_at = clock_timestamp()
                       + least(300, 5 * 2 ^ least(failures, 10)) * interval '1 second'
             WHERE id = (SELECT id FROM core.purges
                          WHERE cleared_at IS NULL AND retry_at <= clock_timestamp()
                          ORDER BY retry_at, id LIMIT 1 FOR UPDATE SKIP LOCKED)
        $$
    """)
    for signature in SIGNATURES:
        op.execute(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC")


def downgrade() -> None:
    raise RuntimeError("Revision 0028 needs a forward fix to preserve unfinished purges")
