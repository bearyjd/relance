"""Raise an item for a voice note, and mark asks the owner reacted to, without any model."""

from alembic import op

revision = "0032"
down_revision = "0031"

SIGNATURES = (
    "crm.raise_voice_note(uuid)",
    "crm.flag_done_reactions(uuid, uuid[])",
)


def upgrade() -> None:
    # The reaction that last marked the item. Timestamps come from the owner's phone, whose clock
    # may be ahead: comparing times alone could count one reaction again after "Still open".
    op.execute("ALTER TABLE crm.item_sources ADD COLUMN done_reaction_at timestamptz")
    # The caller names a message and decides nothing else. The collector calls this under its
    # cursor lock, so two calls for one message never overlap. A citation of any kind shows that
    # the message was handled before. No row is locked: an erasure committed meanwhile has a later
    # event, and a purge step waits for the cursor.
    op.execute("""
        CREATE FUNCTION crm.raise_voice_note(source uuid) RETURNS void
        LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
            WITH raised AS (
                INSERT INTO crm.items
                    (kind, channel, conversation_id, identity_id, summary, confidence)
                SELECT 'fyi', message.channel, message.conversation_id, identity.id,
                       'Voice note from ' || contact.display_name, 1
                  FROM ingest.messages message
                  JOIN ingest.conversations conversation
                    ON conversation.id = message.conversation_id
                  JOIN ingest.identities identity ON identity.id = message.author_identity_id
                  JOIN ingest.contacts contact ON contact.id = identity.contact_id
                 WHERE message.id = source AND message.kind = 'voice_note'
                   AND NOT message.from_me AND message.erased_at IS NULL
                   AND conversation.enabled AND conversation.type = 'direct'
                   AND NOT EXISTS (
                       SELECT 1 FROM crm.item_sources link WHERE link.message_id = message.id)
                RETURNING id
            ), linked AS (
                INSERT INTO crm.item_sources (item_id, message_id, origin)
                SELECT raised.id, source, true FROM raised
            )
            INSERT INTO crm.item_events (item_id, actor, event, to_status)
            SELECT raised.id, 'system', 'voice_note', 'open' FROM raised
        $$
    """)
    # Skin tones and the emoji presentation mark do not change what the owner said. A reaction
    # from before the message was edited answered another text, and one from before the owner said
    # that the item still stands is outdated.
    op.execute(r"""
        CREATE FUNCTION crm.flag_done_reactions(scope uuid, sources uuid[]) RETURNS void
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
        DECLARE
            found_item record;
        BEGIN
            FOR found_item IN
                SELECT item.id, item.status, item.maybe_done FROM crm.items item
                  JOIN ingest.conversations conversation
                    ON conversation.id = item.conversation_id AND conversation.enabled
                 WHERE item.conversation_id = scope AND item.kind = 'ask'
                   AND item.status IN ('open', 'snoozed') AND NOT item.source_redacted
                   AND EXISTS (SELECT 1 FROM crm.item_sources link
                                WHERE link.item_id = item.id AND link.message_id = ANY(sources))
                 ORDER BY item.ref FOR UPDATE OF item
            LOOP
                -- A new statement, so it sees what the owner did while this waited for the item.
                UPDATE crm.item_sources link SET done_reaction_at = reaction.reacted_at
                  FROM ingest.reactions reaction
                  JOIN ingest.messages message ON message.id = reaction.message_id
                 WHERE link.item_id = found_item.id AND link.message_id = ANY(sources)
                   AND message.id = link.message_id AND message.conversation_id = scope
                   AND reaction.author_key = 'me' AND NOT reaction.removed
                   AND regexp_replace(reaction.emoji, '[\U0001F3FB-\U0001F3FF\uFE0F]', '', 'g')
                       IN (U&'\+01F44D', U&'\2705', U&'\2714')
                   AND (message.edited_at IS NULL OR reaction.reacted_at >= message.edited_at)
                   AND (link.done_reaction_at IS NULL
                        OR reaction.reacted_at > link.done_reaction_at)
                   AND reaction.reacted_at > COALESCE((
                       SELECT max(event.at) FROM crm.item_events event
                        WHERE event.item_id = found_item.id AND event.actor = 'user'
                          AND event.event IN ('reopen', 'undo', 'still_open')), '-infinity');
                IF FOUND AND NOT found_item.maybe_done THEN
                    UPDATE crm.items
                       SET maybe_done = true, updated_at =
                           GREATEST(clock_timestamp(), updated_at + interval '1 microsecond')
                     WHERE id = found_item.id;
                    INSERT INTO crm.item_events (item_id, actor, event, from_status, to_status)
                    VALUES (found_item.id, 'system', 'maybe_done', found_item.status,
                            found_item.status);
                END IF;
            END LOOP;
        END;
        $$
    """)
    for signature in SIGNATURES:
        op.execute(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC")


def downgrade() -> None:
    raise RuntimeError("Revision 0032 needs a forward fix to preserve which reactions counted")
