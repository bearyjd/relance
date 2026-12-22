"""Give the relay narrow functions to run owner commands, without any table access."""

from alembic import op

revision = "0017"
down_revision = "0016"

SIGNATURES = (
    "core.stamp_settled()",
    "crm.relay_item_version(uuid)",
    "crm.relay_items(bigint, text)",
    "crm.relay_lock_item(bigint, timestamptz, text)",
    "crm.relay_save_item(bigint, timestamptz)",
    "knowledge.relay_decide_candidate(bigint, text, timestamptz, text)",
    "knowledge.relay_add_note(text, text)",
    "knowledge.relay_count_notes(text)",
    "ingest.relay_contacts(text)",
    "crm.relay_toggle_ignored(uuid)",
)


def upgrade() -> None:
    # Which version of an item or candidate a relay message showed. Null means unknown.
    op.execute("ALTER TABLE relay.outbound_refs ADD COLUMN version text")
    # When the last change was committed. now() is the start of a transaction, so a change that
    # overlaps a typed command would look older than it. The deferred trigger runs at commit,
    # after every lock wait, and covers all writers. Existing rows count as changed now.
    op.execute("""
        CREATE FUNCTION core.stamp_settled() RETURNS trigger
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
        BEGIN
            -- The stamp itself is an update too.
            IF TG_OP = 'UPDATE' AND NEW.settled_at IS DISTINCT FROM OLD.settled_at THEN
                RETURN NULL;
            END IF;
            EXECUTE format('UPDATE %I.%I SET settled_at = clock_timestamp() WHERE id = $1',
                           TG_TABLE_SCHEMA, TG_TABLE_NAME) USING NEW.id;
            RETURN NULL;
        END;
        $$
    """)
    for table in ("crm.items", "knowledge.candidates"):
        op.execute(
            f"ALTER TABLE {table} "
            "ADD COLUMN settled_at timestamptz NOT NULL DEFAULT clock_timestamp()"
        )
        op.execute(
            f"CREATE CONSTRAINT TRIGGER settled AFTER INSERT OR UPDATE ON {table} "
            "DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION core.stamp_settled()"
        )
    # Null until a message is edited, erased or loses its quote.
    op.execute("ALTER TABLE ingest.messages ADD COLUMN settled_at timestamptz")
    op.execute(
        "CREATE CONSTRAINT TRIGGER settled AFTER UPDATE ON ingest.messages "
        "DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION core.stamp_settled()"
    )
    # The item and source revisions the item page compares, as one opaque value.
    op.execute("""
        CREATE FUNCTION crm.relay_item_version(item_key uuid) RETURNS text
        LANGUAGE sql STABLE SET search_path = pg_catalog AS $$
            SELECT encode(sha256(convert_to(jsonb_build_array(
                       extract(epoch FROM item.updated_at), item.status, item.source_redacted,
                       (SELECT jsonb_agg(jsonb_build_array(
                                   link.message_id, message.id,
                                   extract(epoch FROM message.edited_at),
                                   message.quote_author_key, message.quote_ts_ms,
                                   message.erased_reason, message.body_enc IS NOT NULL
                               ) ORDER BY link.message_id)
                          FROM crm.item_source_privacy link
                          LEFT JOIN ingest.messages message ON message.id = link.message_id
                           AND message.conversation_id = item.conversation_id
                         WHERE link.item_id = item.id)
                   )::text, 'UTF8')), 'hex')
              FROM crm.items item WHERE item.id = item_key
        $$
    """)
    # Active items, one item by number, or items matching a search. Only enabled conversations.
    # An item whose source was erased keeps its number and loses everything the source said.
    op.execute("""
        CREATE FUNCTION crm.relay_items(item_ref bigint, term text) RETURNS TABLE (
            ref bigint, kind text, channel text, status text, confidence real, summary text,
            who text, contact_id uuid, conversation_id uuid, source_id uuid, said_at timestamptz,
            due_at timestamptz, created_at timestamptz, ignored boolean, hidden boolean,
            version text
        ) LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog AS $$
            SELECT item.ref, item.kind, item.channel, item.status, item.confidence,
                   CASE WHEN NOT safety.hidden THEN item.summary END,
                   COALESCE(contact.display_name, conversation.title), contact.id,
                   conversation.id, source.id, source.sent_at,
                   CASE WHEN NOT safety.hidden THEN item.due_at END,
                   item.created_at, COALESCE(pref.ignored, false), safety.hidden,
                   crm.relay_item_version(item.id)
              FROM crm.items item
              JOIN ingest.conversations conversation ON conversation.id = item.conversation_id
              LEFT JOIN ingest.identities identity ON identity.id = item.identity_id
              LEFT JOIN ingest.contacts contact ON contact.id = identity.contact_id
              LEFT JOIN crm.contact_prefs pref ON pref.contact_id = contact.id
              CROSS JOIN LATERAL (
                  SELECT item.source_redacted OR EXISTS (
                      SELECT 1 FROM crm.item_source_privacy link
                        LEFT JOIN ingest.messages message ON message.id = link.message_id
                         AND message.conversation_id = conversation.id
                       WHERE link.item_id = item.id
                         AND (message.id IS NULL OR message.erased_reason = 'remote')
                  ) AS hidden
              ) safety
              LEFT JOIN LATERAL (
                  SELECT message.id, message.sent_at
                    FROM crm.item_sources link
                    JOIN ingest.messages message ON message.id = link.message_id
                     AND message.conversation_id = conversation.id
                   WHERE link.item_id = item.id
                   ORDER BY message.sent_ts_ms, message.id LIMIT 1
              ) source ON NOT safety.hidden
             WHERE conversation.enabled AND CASE
                 WHEN item_ref IS NOT NULL THEN item.ref = item_ref
                 WHEN term IS NOT NULL THEN NOT safety.hidden AND
                     to_tsvector('simple', item.summary) @@ plainto_tsquery('simple', term)
                 ELSE item.status IN ('open', 'snoozed')
             END
        $$
    """)
    # Lock an item for one command. `shown` is the version a quoted message showed, or `seen` is
    # when a typed command was written. Any other version, or a later change to the item or to a
    # message behind it, makes the command stale, as on the item page. The conversation lock
    # comes first, in the order ingest uses, and holds off edits and erasures.
    op.execute("""
        CREATE FUNCTION crm.relay_lock_item(
            item_ref bigint, seen timestamptz, shown text
        ) RETURNS TABLE (
            status text, kind text, created_at timestamptz, snoozed_until timestamptz,
            resolution text, dismiss_reason text, closed_at timestamptz, changed boolean
        ) LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
        DECLARE
            scope uuid;
            chosen record;
        BEGIN
            IF num_nonnulls(seen, shown) <> 1
               OR current_setting('transaction_isolation') <> 'read committed' THEN
                RAISE EXCEPTION 'Invalid relay item command' USING ERRCODE = '22023';
            END IF;
            SELECT item.conversation_id INTO scope FROM crm.items item WHERE item.ref = item_ref;
            PERFORM 1 FROM ingest.conversations conversation
             WHERE conversation.id = scope AND conversation.enabled FOR SHARE;
            IF NOT FOUND THEN
                RETURN;
            END IF;
            SELECT * INTO chosen FROM crm.items item
             WHERE item.ref = item_ref AND item.conversation_id = scope FOR UPDATE;
            IF NOT FOUND THEN
                RETURN;
            END IF;
            RETURN QUERY SELECT chosen.status, chosen.kind, chosen.created_at,
                chosen.snoozed_until, chosen.resolution, chosen.dismiss_reason, chosen.closed_at,
                CASE WHEN shown IS NOT NULL
                     THEN crm.relay_item_version(chosen.id) IS DISTINCT FROM shown
                     ELSE chosen.settled_at > seen OR EXISTS (
                         SELECT 1 FROM crm.item_source_privacy link
                           JOIN ingest.messages message ON message.id = link.message_id
                          WHERE link.item_id = chosen.id AND message.settled_at > seen
                     )
                END;
        END;
        $$
    """)
    # The only item writes the relay has: done without `until`, snoozed with it.
    op.execute("""
        CREATE FUNCTION crm.relay_save_item(item_ref bigint, until timestamptz) RETURNS void
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
        DECLARE
            chosen record;
            at timestamptz;
            target text := CASE WHEN until IS NULL THEN 'done' ELSE 'snoozed' END;
        BEGIN
            SELECT item.id, item.status INTO chosen FROM crm.items item
              JOIN ingest.conversations conversation ON conversation.id = item.conversation_id
             WHERE item.ref = item_ref AND conversation.enabled FOR UPDATE OF item;
            at := clock_timestamp();
            IF NOT FOUND OR until <= at
               OR NOT (chosen.status = 'open' OR (until IS NULL AND chosen.status = 'snoozed')) THEN
                RAISE EXCEPTION 'Invalid relay item command' USING ERRCODE = '22023';
            END IF;
            UPDATE crm.items item
               SET status = target, snoozed_until = until,
                   resolution = CASE WHEN until IS NULL THEN 'user' END, dismiss_reason = NULL,
                   closed_at = CASE WHEN until IS NULL THEN at END,
                   updated_at = GREATEST(at, item.updated_at + interval '1 microsecond')
             WHERE item.id = chosen.id;
            INSERT INTO crm.item_events (item_id, actor, event, from_status, to_status, at)
                VALUES (chosen.id, 'user',
                        CASE WHEN until IS NULL THEN 'done' ELSE 'snooze' END,
                        chosen.status, target, at);
        END;
        $$
    """)
    # Approve or reject the revision the owner had seen, given as for an item. Returns the new
    # revision. Every other rule is decide_candidate's.
    op.execute("""
        CREATE FUNCTION knowledge.relay_decide_candidate(
            candidate_ref bigint, decision text, seen timestamptz, shown text
        ) RETURNS TABLE (code text, version text)
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
        DECLARE
            scope uuid;
            chosen record;
            answer text;
        BEGIN
            IF num_nonnulls(seen, shown) <> 1
               OR decision IS NULL OR decision NOT IN ('approve', 'reject')
               OR current_setting('transaction_isolation') <> 'read committed' THEN
                RAISE EXCEPTION 'Invalid relay candidate command' USING ERRCODE = '22023';
            END IF;
            SELECT candidate.conversation_id INTO scope FROM knowledge.candidates candidate
             WHERE candidate.ref = candidate_ref;
            PERFORM 1 FROM ingest.conversations conversation
             WHERE conversation.id = scope
               AND conversation.enabled AND conversation.knowledge_enabled
               FOR NO KEY UPDATE;
            IF NOT FOUND THEN
                RETURN QUERY SELECT 'not_found', NULL::text;
                RETURN;
            END IF;
            SELECT candidate.revision, candidate.settled_at INTO chosen
              FROM knowledge.candidates candidate
             WHERE candidate.ref = candidate_ref AND candidate.conversation_id = scope
               FOR UPDATE;
            IF NOT FOUND THEN
                RETURN QUERY SELECT 'not_found', NULL::text;
                RETURN;
            END IF;
            IF chosen.revision::text <> shown OR chosen.settled_at > seen THEN
                RETURN QUERY SELECT 'changed', NULL::text;
                RETURN;
            END IF;
            SELECT result.code INTO STRICT answer FROM knowledge.decide_candidate(
                scope, candidate_ref, decision, chosen.revision, NULL, NULL
            ) result;
            RETURN QUERY SELECT answer, candidate.revision::text
              FROM knowledge.candidates candidate WHERE candidate.ref = candidate_ref;
        END;
        $$
    """)
    op.execute("""
        CREATE FUNCTION knowledge.relay_add_note(title text, memo text) RETURNS void
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
        DECLARE
            note_key uuid;
        BEGIN
            IF title IS NULL OR memo IS NULL
               OR char_length(btrim(title)) NOT BETWEEN 1 AND 200
               OR char_length(btrim(memo)) NOT BETWEEN 1 AND 4000 THEN
                RAISE EXCEPTION 'Invalid note' USING ERRCODE = '22023';
            END IF;
            INSERT INTO knowledge.notes (origin, subject, body)
                VALUES ('command', btrim(title), btrim(memo)) RETURNING id INTO note_key;
            INSERT INTO knowledge.sink_deliveries (note_id, sink, op)
                VALUES (note_key, 'vault', 'upsert');
        END;
        $$
    """)
    # The same notes the search page would show, as a count.
    op.execute("""
        CREATE FUNCTION knowledge.relay_count_notes(term text) RETURNS bigint
        LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog AS $$
            SELECT count(*) FROM knowledge.notes note
              LEFT JOIN ingest.conversations conversation
                ON conversation.id = note.conversation_id
             WHERE NOT note.source_redacted
               AND (note.conversation_id IS NULL OR conversation.enabled)
               AND to_tsvector('simple', note.subject || ' ' || note.body)
                   @@ plainto_tsquery('simple', term)
               AND (note.origin <> 'candidate' OR (
                   conversation.knowledge_enabled AND EXISTS (
                       SELECT 1 FROM knowledge.candidate_source_privacy link
                        WHERE link.candidate_id = note.candidate_id
                   ) AND NOT EXISTS (
                       SELECT 1 FROM knowledge.candidate_source_privacy link
                         LEFT JOIN ingest.messages source ON source.id = link.message_id
                          AND source.conversation_id = conversation.id
                        WHERE link.candidate_id = note.candidate_id
                          AND (source.id IS NULL OR source.erased_reason = 'remote')
                   )
               ))
        $$
    """)
    # Contacts seen in an enabled conversation, whole-name matches first.
    op.execute("""
        CREATE FUNCTION ingest.relay_contacts(name text) RETURNS TABLE (
            id uuid, display_name text, exact boolean, ignored boolean
        ) LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog AS $$
            SELECT contact.id, contact.display_name,
                   lower(btrim(contact.display_name)) = lower(btrim(name)) AS exact,
                   COALESCE(pref.ignored, false)
              FROM ingest.contacts contact
              LEFT JOIN crm.contact_prefs pref ON pref.contact_id = contact.id
             WHERE strpos(lower(contact.display_name), lower(btrim(name))) > 0
               AND EXISTS (
                   SELECT 1 FROM ingest.identities identity
                     JOIN ingest.messages source ON source.author_identity_id = identity.id
                     JOIN ingest.conversations conversation
                       ON conversation.id = source.conversation_id
                    WHERE identity.contact_id = contact.id AND conversation.enabled
               )
             ORDER BY exact DESC, contact.display_name, contact.id LIMIT 21
        $$
    """)
    # Flip whether the contact is left out of digests. Returns NULL if it is not visible.
    op.execute("""
        CREATE FUNCTION crm.relay_toggle_ignored(contact_key uuid) RETURNS boolean
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
        DECLARE
            answer boolean;
        BEGIN
            IF NOT ingest.web_contact_visible(contact_key, NULL) THEN
                RETURN NULL;
            END IF;
            INSERT INTO crm.contact_prefs AS pref (contact_id, ignored) VALUES (contact_key, true)
            ON CONFLICT (contact_id) DO UPDATE SET ignored = NOT pref.ignored
            RETURNING pref.ignored INTO answer;
            RETURN answer;
        END;
        $$
    """)
    for signature in SIGNATURES:
        op.execute(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC")


def downgrade() -> None:
    raise RuntimeError("Revision 0017 needs a forward fix to preserve relay access rules")
