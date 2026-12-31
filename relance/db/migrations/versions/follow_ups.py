"""Let the relay list who is waiting or due, and take `skip` and a tier for someone it listed.

The list holds names, numbers and dates, never message text. `crm.follow_ups` keeps the number the
owner types for a person, up to when their messages need no reply, and until when reaching out to
them is put off. A purge deletes the row.
"""

from alembic import op
from sqlalchemy import text

revision = "0039"
down_revision = "0038"

PEOPLE = "crm.follow_people()"
NUMBER = "crm.relay_number_people(uuid[])"
SKIP = "crm.relay_skip(bigint, timestamptz)"
TIER = "crm.relay_set_tier(bigint, integer)"
PUT_OFF = "crm.relay_put_off(bigint, date)"
SAVE = "crm.web_save_profile(uuid, integer, text, text, text, text[], text, integer, date)"
REQUEST = "core.web_request_purge(text, uuid, text)"
ADVANCE = "core.advance_purge(integer)"


def _revise(signature: str, anchor: str, addition: str) -> None:
    """Add a statement before an existing one, which keeps the function's owner and grants."""
    query = text("SELECT pg_get_functiondef(CAST(:signature AS regprocedure))")
    definition = op.get_bind().execute(query, {"signature": signature}).scalar_one()
    if definition.count(anchor) != 1:
        raise RuntimeError(f"Unexpected definition of {signature}")
    op.execute(definition.replace(anchor, addition + anchor))


def upgrade() -> None:
    op.execute("""
        CREATE TABLE crm.follow_ups (
            contact_id    uuid PRIMARY KEY,
            ref           bigint GENERATED ALWAYS AS IDENTITY UNIQUE,
            skipped_upto  timestamptz,
            later_on      date
        )
    """)
    # One row per person the People pages list. A profile is chosen as those pages choose it: the
    # person's own, else that of the latest contact merged into them. `settled` means their latest
    # direct messages need no reply: the owner reacted, or skipped them. `waiting_since` is their
    # first direct message after the owner last wrote, reacted or skipped. `reachable` means an
    # enabled conversation, without which nothing can tell whether the owner wrote.
    op.execute("""
        CREATE FUNCTION crm.follow_people() RETURNS TABLE (
            contact_id uuid, name text, tier smallint, cadence_days integer, next_on date,
            last_theirs timestamptz, theirs_sent timestamptz, last_mine timestamptz,
            settled boolean, ignored boolean, waiting_since timestamptz, reachable boolean,
            later_on date
        ) LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
            WITH RECURSIVE links AS (
                SELECT log.id, log.source_contact_id AS source, log.target_contact_id AS target
                  FROM ingest.merge_log log
                 WHERE log.undone_at IS NULL AND NOT EXISTS (
                       SELECT 1 FROM ingest.identities identity
                        WHERE identity.contact_id = log.source_contact_id)
            ), tree(root, member, depth, link) AS (
                SELECT target, source, 1, id FROM links
                UNION
                SELECT tree.root, links.source, tree.depth + 1, links.id
                  FROM tree JOIN links ON links.target = tree.member
                 WHERE tree.depth < 100
            ), filled AS (
                SELECT profile.* FROM crm.contact_profiles profile
                 WHERE profile.tier IS NOT NULL OR profile.cadence_days IS NOT NULL
                    OR profile.next_on IS NOT NULL OR cardinality(profile.tags) > 0
                    OR profile.company || profile.role || profile.met || profile.notes <> ''
            ), inherited AS (
                SELECT DISTINCT ON (tree.root) tree.root, filled.tier, filled.cadence_days,
                       filled.next_on
                  FROM tree JOIN filled ON filled.contact_id = tree.member
                 ORDER BY tree.root, tree.depth, tree.link DESC
            ), chats AS (
                SELECT found.contact_id, found.conversation_id
                  FROM ingest.web_person_chats(NULL) found
            ), direct AS (
                SELECT chats.contact_id, chats.conversation_id
                  FROM chats JOIN ingest.conversations chat ON chat.id = chats.conversation_id
                 WHERE chat.type = 'direct' AND chat.enabled
            ), sent AS (
                SELECT direct.contact_id, message.id, message.sent_at, message.from_me
                  FROM direct
                  JOIN ingest.messages message ON message.conversation_id = direct.conversation_id
                 WHERE message.erased_reason IS DISTINCT FROM 'remote'
                   AND (message.from_me OR EXISTS (
                           SELECT 1 FROM ingest.identities identity
                            WHERE identity.id = message.author_identity_id
                              AND identity.contact_id = direct.contact_id))
            ), traffic AS (
                -- A sender sets the time; one far ahead would overflow a due date.
                SELECT sent.contact_id,
                       max(sent.sent_at) FILTER (WHERE sent.from_me) AS mine_sent,
                       max(least(sent.sent_at, now())) FILTER (WHERE NOT sent.from_me) AS theirs,
                       max(sent.sent_at) FILTER (WHERE NOT sent.from_me) AS theirs_sent,
                       max(least(sent.sent_at, now())) FILTER (WHERE sent.from_me) AS mine
                  FROM sent GROUP BY sent.contact_id
            ), reacted AS (
                -- A reaction answers up to when it was made, and at least the message it is on.
                SELECT sent.contact_id,
                       max(greatest(reaction.reacted_at,
                                    CASE WHEN NOT sent.from_me THEN sent.sent_at END)) AS upto
                  FROM sent JOIN ingest.reactions reaction ON reaction.message_id = sent.id
                 WHERE reaction.author_key = 'me' AND NOT reaction.removed
                 GROUP BY sent.contact_id
            )
            SELECT contact.id, contact.display_name,
                   CASE WHEN own.contact_id IS NULL THEN inherited.tier ELSE own.tier END,
                   CASE WHEN own.contact_id IS NULL THEN inherited.cadence_days
                        ELSE own.cadence_days END,
                   CASE WHEN own.contact_id IS NULL THEN inherited.next_on ELSE own.next_on END,
                   traffic.theirs, traffic.theirs_sent, traffic.mine,
                   COALESCE(kept.skipped_upto >= traffic.theirs_sent, false) OR EXISTS (
                       SELECT 1 FROM sent
                         JOIN ingest.reactions reaction ON reaction.message_id = sent.id
                        WHERE sent.contact_id = contact.id AND reaction.author_key = 'me'
                          AND NOT reaction.removed
                          AND (reaction.reacted_at >= traffic.theirs_sent
                               OR (NOT sent.from_me AND sent.sent_at >= traffic.theirs_sent))),
                   COALESCE(pref.ignored, false),
                   (SELECT min(least(sent.sent_at, now())) FROM sent
                     WHERE sent.contact_id = contact.id AND NOT sent.from_me
                       AND sent.sent_at > COALESCE(
                           greatest(traffic.mine_sent, reacted.upto, kept.skipped_upto),
                           '-infinity')),
                   EXISTS (SELECT 1 FROM chats WHERE chats.contact_id = contact.id),
                   kept.later_on
              FROM ingest.contacts contact
              LEFT JOIN crm.contact_profiles own ON own.contact_id = contact.id
              LEFT JOIN inherited ON inherited.root = contact.id
              LEFT JOIN traffic ON traffic.contact_id = contact.id
              LEFT JOIN reacted ON reacted.contact_id = contact.id
              LEFT JOIN crm.follow_ups kept ON kept.contact_id = contact.id
              LEFT JOIN crm.contact_prefs pref ON pref.contact_id = contact.id
             WHERE contact.display_name <> ''
               AND NOT EXISTS (SELECT 1 FROM links WHERE links.source = contact.id)
               AND NOT EXISTS (SELECT 1 FROM core.purges purge
                                WHERE contact.id = ANY(purge.contact_ids))
               AND (EXISTS (SELECT 1 FROM chats WHERE chats.contact_id = contact.id)
                    OR EXISTS (SELECT 1 FROM filled WHERE filled.contact_id = contact.id)
                    OR (own.contact_id IS NULL AND inherited.root IS NOT NULL))
        $$
    """)
    # The contact rows are locked first, as a purge request locks them, so neither passes the other.
    op.execute("""
        CREATE FUNCTION crm.relay_number_people(contact_keys uuid[])
        RETURNS TABLE (contact_id uuid, ref bigint)
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
        #variable_conflict use_column
        BEGIN
            PERFORM ingest.web_lock_contacts(contact_keys);
            INSERT INTO crm.follow_ups (contact_id)
            SELECT contact.id FROM ingest.contacts contact
             WHERE contact.id = ANY(contact_keys) AND contact.display_name <> ''
               AND NOT EXISTS (SELECT 1 FROM core.purges purge
                                WHERE contact.id = ANY(purge.contact_ids))
               -- An insert that conflicts would still use up a number.
               AND NOT EXISTS (SELECT 1 FROM crm.follow_ups kept WHERE kept.contact_id = contact.id)
             ORDER BY contact.display_name, contact.id
            ON CONFLICT (contact_id) DO NOTHING;
            RETURN QUERY SELECT kept.contact_id, kept.ref FROM crm.follow_ups kept
                          WHERE kept.contact_id = ANY(contact_keys);
        END;
        $$
    """)
    # What the owner had seen is what was sent by the time they wrote, give or take a phone clock.
    op.execute("""
        CREATE FUNCTION crm.relay_skip(person bigint, written timestamptz)
        RETURNS TABLE (code text, name text, contact_id uuid)
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
        #variable_conflict use_column
        DECLARE
            key uuid;
            listing record;
        BEGIN
            SELECT kept.contact_id INTO key FROM crm.follow_ups kept WHERE kept.ref = person;
            PERFORM ingest.web_lock_contacts(ARRAY[key]);
            SELECT * INTO listing FROM crm.follow_people() listed WHERE listed.contact_id = key;
            IF NOT FOUND OR NOT listing.reachable THEN
                RETURN QUERY SELECT 'unknown'::text, ''::text, NULL::uuid;
            ELSIF listing.settled OR listing.theirs_sent IS NULL
                  OR listing.last_mine >= listing.last_theirs THEN
                RETURN QUERY SELECT 'not_waiting'::text, listing.name, key;
            ELSIF listing.theirs_sent > written + interval '2 minutes' THEN
                RETURN QUERY SELECT 'newer'::text, listing.name, key;
            ELSE
                UPDATE crm.follow_ups SET skipped_upto = listing.theirs_sent WHERE contact_id = key;
                RETURN QUERY SELECT 'skipped'::text, listing.name, key;
            END IF;
        END;
        $$
    """)
    # The relay works out who is due, and by how long to put them off.
    op.execute("""
        CREATE FUNCTION crm.relay_put_off(person bigint, until date) RETURNS boolean
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
        DECLARE
            key uuid;
        BEGIN
            SELECT kept.contact_id INTO key FROM crm.follow_ups kept WHERE kept.ref = person;
            PERFORM ingest.web_lock_contacts(ARRAY[key]);
            IF NOT EXISTS (SELECT 1 FROM crm.follow_people() listed
                            WHERE listed.contact_id = key AND listed.reachable) THEN
                RETURN false;
            END IF;
            UPDATE crm.follow_ups SET later_on = until WHERE contact_id = key;
            RETURN true;
        END;
        $$
    """)
    # As saving the profile page does: the profile shown, with this tier, on the listed contact.
    op.execute("""
        CREATE FUNCTION crm.relay_set_tier(person bigint, new_tier integer)
        RETURNS TABLE (name text, cadence_days integer)
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
        #variable_conflict use_column
        DECLARE
            key uuid;
            listing record;
        BEGIN
            SELECT kept.contact_id INTO key FROM crm.follow_ups kept WHERE kept.ref = person;
            PERFORM ingest.web_lock_contacts(ARRAY[key]);
            SELECT * INTO listing FROM crm.follow_people() listed WHERE listed.contact_id = key;
            IF NOT FOUND OR NOT listing.reachable THEN
                RETURN;
            END IF;
            -- A new tier is a new cadence, so an earlier put-off no longer stands.
            UPDATE crm.follow_ups SET later_on = NULL
             WHERE contact_id = key AND listing.tier IS DISTINCT FROM new_tier;
            WITH RECURSIVE merged(id, depth, link) AS (
                SELECT key, 0, 0::bigint
                UNION
                SELECT log.source_contact_id, merged.depth + 1, log.id::bigint
                  FROM merged JOIN ingest.merge_log log ON log.target_contact_id = merged.id
                 WHERE log.undone_at IS NULL AND merged.depth < 100 AND NOT EXISTS (
                       SELECT 1 FROM ingest.identities identity
                        WHERE identity.contact_id = log.source_contact_id)
            ), shown AS (
                SELECT profile.* FROM merged
                  JOIN crm.contact_profiles profile ON profile.contact_id = merged.id
                 WHERE merged.depth = 0
                    OR profile.tier IS NOT NULL OR profile.cadence_days IS NOT NULL
                    OR profile.next_on IS NOT NULL OR cardinality(profile.tags) > 0
                    OR profile.company || profile.role || profile.met || profile.notes <> ''
                 ORDER BY merged.depth, merged.link DESC LIMIT 1
            )
            INSERT INTO crm.contact_profiles AS profile
                (contact_id, tier, company, role, met, tags, notes, cadence_days, next_on)
            SELECT key, new_tier, COALESCE(shown.company, ''), COALESCE(shown.role, ''),
                   COALESCE(shown.met, ''), COALESCE(shown.tags, '{}'), COALESCE(shown.notes, ''),
                   shown.cadence_days, shown.next_on
              FROM (SELECT 1) one LEFT JOIN shown ON true
            ON CONFLICT (contact_id) DO UPDATE SET tier = EXCLUDED.tier, updated_at = now();
            RETURN QUERY SELECT listing.name, listing.cadence_days;
        END;
        $$
    """)
    for signature in (PEOPLE, NUMBER, SKIP, TIER, PUT_OFF):
        op.execute(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC")
    # Choosing a tier, a number of days or a date replaces an earlier put-off.
    _revise(
        SAVE,
        "INSERT INTO crm.contact_profiles AS profile",
        """UPDATE crm.follow_ups SET later_on = NULL
             WHERE contact_id = contact_key AND NOT EXISTS (
                   SELECT 1 FROM crm.contact_profiles saved
                    WHERE saved.contact_id = contact_key
                      AND (saved.tier, saved.cadence_days, saved.next_on)
                          IS NOT DISTINCT FROM (new_tier, new_cadence, new_next));
            """,
    )
    _revise(
        REQUEST,
        "DELETE FROM crm.contact_profiles WHERE contact_id = ANY(scope.contact_ids);",
        "DELETE FROM crm.follow_ups WHERE contact_id = ANY(scope.contact_ids);\n            ",
    )
    _revise(
        ADVANCE,
        "DELETE FROM crm.contact_profiles WHERE contact_id = ANY(people);",
        "DELETE FROM crm.follow_ups WHERE contact_id = ANY(people);\n            ",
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
                'command.skip', 'command.key', 'command.important', 'command.casual'))
    """)


def downgrade() -> None:
    raise RuntimeError("Revision 0039 needs a forward fix to preserve follow-up numbers")
