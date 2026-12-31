"""Circles, the two help fields, "we talked", putting a reply off, and the weekly reconnect.

The owner labels a person's circle and writes how each could help the other; both are profile
fields. `crm.follow_ups` also keeps when the owner last talked with someone outside any chat, and
up to which message a reply is put off. `crm.reconnects` keeps the one person picked each week to
get back in touch with. A purge deletes all of it.
"""

from alembic import op
from sqlalchemy import text

revision = "0040"
down_revision = "0039"

PEOPLE = "crm.follow_people()"
SHOWN = "crm.shown_profile(uuid)"
SAVE = "crm.web_save_profile(uuid, integer, text, text, text, text[], text, integer, date)"
TIER = "crm.relay_set_tier(bigint, integer)"
REQUEST = "core.web_request_purge(text, uuid, text)"
ADVANCE = "core.advance_purge(integer)"
OWN = "crm.own_profile(uuid)"
LISTED = "crm.web_listed(uuid)"
CIRCLE = "crm.web_set_circle(uuid, text)"
HELP = "crm.web_save_help(uuid, text, text)"
TALKED = "crm.web_talked(uuid, timestamptz, timestamptz)"
LATER = "crm.web_later(uuid, date, timestamptz)"
VIPS = "crm.follow_vips()"
NUMBER = "ingest.web_signal_number(uuid)"
SNOOZED = "crm.follow_snoozed()"
RELAY_TALKED = "crm.relay_talked(bigint, timestamptz)"
RECONNECT = "crm.reconnect(date, timestamptz)"
DISMISS = "crm.web_dismiss_reconnect(date, uuid)"
RELAY_DISMISS = "crm.relay_dismiss_reconnect(date, bigint)"


def _revise(signature: str, anchor: str, replacement: str) -> None:
    """Replace one piece of a function, which keeps its owner and grants."""
    query = text("SELECT pg_get_functiondef(CAST(:signature AS regprocedure))")
    definition = op.get_bind().execute(query, {"signature": signature}).scalar_one()
    if definition.count(anchor) != 1:
        raise RuntimeError(f"Unexpected definition of {signature}")
    op.execute(definition.replace(anchor, replacement))


def _before(signature: str, anchor: str, addition: str) -> None:
    _revise(signature, anchor, addition + anchor)


def upgrade() -> None:
    op.execute("""
        ALTER TABLE crm.contact_profiles
            ADD COLUMN circle text NOT NULL DEFAULT ''
                CHECK (circle IN ('', 'personal', 'work', 'network')),
            ADD COLUMN they_help text NOT NULL DEFAULT '' CHECK (char_length(they_help) <= 1000),
            ADD COLUMN i_help text NOT NULL DEFAULT '' CHECK (char_length(i_help) <= 1000)
    """)
    op.execute("""
        ALTER TABLE crm.follow_ups
            ADD COLUMN talked_at timestamptz,
            ADD COLUMN snoozed_upto timestamptz
    """)
    op.execute("""
        CREATE TABLE crm.reconnects (
            week        date PRIMARY KEY,
            contact_id  uuid NOT NULL,
            dismissed   boolean NOT NULL DEFAULT false
        )
    """)
    # A profile with only one of the new fields is a filled one, and is inherited like the rest.
    filled = "profile.company || profile.role || profile.met || profile.notes"
    for signature in (PEOPLE, SHOWN):
        _revise(
            signature,
            filled,
            filled + " || profile.circle || profile.they_help || profile.i_help",
        )
    # A talk outside any chat counts as the owner's latest word to them, unless something they
    # sent is still unanswered: the talk covers only what the owner had seen.
    _revise(
        PEOPLE,
        "max(stored.later_on) AS later_on",
        "max(stored.later_on) AS later_on, max(stored.talked_at) AS talked_at",
    )
    _revise(
        PEOPLE,
        "traffic.theirs, traffic.theirs_sent, traffic.mine,",
        "traffic.theirs, traffic.theirs_sent, CASE WHEN unanswered.since IS NULL "
        "THEN greatest(traffic.mine, kept.talked_at) ELSE traffic.mine END,",
    )
    # Writing part of a profile must not lose the rest of one shown from a merged record.
    op.execute("""
        CREATE FUNCTION crm.own_profile(contact_key uuid) RETURNS void
        LANGUAGE sql SET search_path = pg_catalog, pg_temp AS $$
            INSERT INTO crm.contact_profiles
                (contact_id, tier, company, role, met, tags, notes, cadence_days, next_on,
                 circle, they_help, i_help)
            SELECT contact_key, shown.tier, shown.company, shown.role, shown.met, shown.tags,
                   shown.notes, shown.cadence_days, shown.next_on, shown.circle,
                   shown.they_help, shown.i_help
              FROM crm.shown_profile(contact_key) shown
            ON CONFLICT (contact_id) DO NOTHING
        $$
    """)
    for signature in (SAVE, TIER):
        key = "contact_key" if signature == SAVE else "key"
        _before(
            signature,
            "INSERT INTO crm.contact_profiles AS profile",
            f"PERFORM crm.own_profile({key});\n            ",
        )
    # As saving the profile checks: someone a page can show, and no purge under way. The contact
    # row is locked first, as a purge request locks it, so neither passes the other.
    op.execute("""
        CREATE FUNCTION crm.web_listed(contact_key uuid) RETURNS boolean
        LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
        BEGIN
            PERFORM ingest.web_lock_contacts(ARRAY[contact_key]);
            RETURN EXISTS (SELECT 1 FROM ingest.contacts
                            WHERE id = contact_key AND display_name <> '')
               AND NOT EXISTS (SELECT 1 FROM core.purges purge
                                WHERE contact_key = ANY(purge.contact_ids))
               AND (EXISTS (SELECT 1 FROM ingest.web_person_chats(contact_key))
                    OR EXISTS (SELECT 1 FROM crm.shown_profile(contact_key)));
        END;
        $$
    """)
    op.execute("""
        CREATE FUNCTION crm.web_set_circle(contact_key uuid, new_circle text) RETURNS boolean
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
        BEGIN
            IF NOT crm.web_listed(contact_key) THEN
                RETURN false;
            END IF;
            PERFORM crm.own_profile(contact_key);
            INSERT INTO crm.contact_profiles AS profile (contact_id, circle)
            VALUES (contact_key, new_circle)
            ON CONFLICT (contact_id) DO UPDATE SET circle = EXCLUDED.circle, updated_at = now();
            RETURN true;
        END;
        $$
    """)
    op.execute("""
        CREATE FUNCTION crm.web_save_help(contact_key uuid, new_they text, new_mine text)
        RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER
        SET search_path = pg_catalog, pg_temp AS $$
        BEGIN
            IF NOT crm.web_listed(contact_key) THEN
                RETURN false;
            END IF;
            PERFORM crm.own_profile(contact_key);
            INSERT INTO crm.contact_profiles AS profile (contact_id, they_help, i_help)
            VALUES (contact_key, new_they, new_mine)
            ON CONFLICT (contact_id) DO UPDATE SET
                they_help = EXCLUDED.they_help, i_help = EXCLUDED.i_help, updated_at = now();
            RETURN true;
        END;
        $$
    """)
    # `seen` is their latest message the owner had in front of them. `skipped_upto` answers up to
    # it and no further, so a newer one still waits. A talk starts a new cadence, so an earlier
    # put-off no longer stands.
    op.execute("""
        CREATE FUNCTION crm.web_talked(contact_key uuid, at timestamptz, seen timestamptz)
        RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER
        SET search_path = pg_catalog, pg_temp AS $$
        DECLARE
            upto timestamptz;
        BEGIN
            IF NOT crm.web_listed(contact_key) THEN
                RETURN false;
            END IF;
            IF seen IS NOT NULL THEN
                SELECT least(seen, listed.theirs_sent) INTO upto FROM crm.follow_people() listed
                 WHERE listed.contact_id = contact_key;
            END IF;
            PERFORM crm.end_put_off(contact_key);
            INSERT INTO crm.follow_ups AS kept (contact_id, talked_at, skipped_upto)
            VALUES (contact_key, least(at, now()), upto)
            ON CONFLICT (contact_id) DO UPDATE SET
                talked_at = greatest(kept.talked_at, EXCLUDED.talked_at),
                skipped_upto = greatest(kept.skipped_upto, EXCLUDED.skipped_upto);
            RETURN true;
        END;
        $$
    """)
    # Not now: nothing is due before `until`, and what the owner had seen is not listed as
    # waiting until then. A newer message is. It also takes them off this week's reconnect.
    op.execute("""
        CREATE FUNCTION crm.web_later(contact_key uuid, until date, seen timestamptz)
        RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER
        SET search_path = pg_catalog, pg_temp AS $$
        DECLARE
            upto timestamptz;
        BEGIN
            IF NOT crm.web_listed(contact_key) THEN
                RETURN false;
            END IF;
            IF seen IS NOT NULL THEN
                SELECT least(seen, listed.theirs_sent) INTO upto FROM crm.follow_people() listed
                 WHERE listed.contact_id = contact_key;
            END IF;
            PERFORM crm.end_put_off(contact_key);
            INSERT INTO crm.follow_ups (contact_id, later_on, snoozed_upto)
            VALUES (contact_key, until, upto)
            ON CONFLICT (contact_id) DO UPDATE SET
                later_on = EXCLUDED.later_on, snoozed_upto = EXCLUDED.snoozed_upto;
            UPDATE crm.reconnects SET dismissed = true WHERE contact_id = contact_key;
            RETURN true;
        END;
        $$
    """)
    op.execute("""
        CREATE FUNCTION crm.follow_vips() RETURNS SETOF uuid
        LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
            SELECT pref.contact_id FROM crm.contact_prefs pref WHERE pref.vip
        $$
    """)
    # The web role reads no number but through this: one person's, still encrypted, and only if
    # they have an enabled direct Signal chat.
    op.execute("""
        CREATE FUNCTION ingest.web_signal_number(contact_key uuid)
        RETURNS TABLE (identity_id uuid, number_enc bytea, key_version integer)
        LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
            SELECT number.identity_id, number.number_enc, number.key_version
              FROM ingest.signal_numbers number
              JOIN ingest.identities identity ON identity.id = number.identity_id
             WHERE identity.contact_id = contact_key
               AND EXISTS (SELECT 1 FROM ingest.web_person_chats(contact_key) found
                             JOIN ingest.conversations chat ON chat.id = found.conversation_id
                            WHERE chat.channel = 'signal' AND chat.type = 'direct'
                              AND chat.enabled)
             ORDER BY number.identity_id LIMIT 1
        $$
    """)
    # Up to which message each person's reply was put off, and until when if it still is. Someone
    # whose wait began before that message is not merely counted as old when they return. A record
    # merged away counts for the one that remains, as its put-off does.
    op.execute("""
        CREATE FUNCTION crm.follow_snoozed()
        RETURNS TABLE (contact_id uuid, upto timestamptz, until date)
        LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
            WITH RECURSIVE up(id, upto, until, depth) AS (
                SELECT kept.contact_id, kept.snoozed_upto, kept.later_on, 0
                  FROM crm.follow_ups kept
                 WHERE kept.snoozed_upto IS NOT NULL
                UNION
                SELECT log.target_contact_id, up.upto, up.until, up.depth + 1
                  FROM up JOIN ingest.merge_log log ON log.source_contact_id = up.id
                 WHERE log.undone_at IS NULL AND up.depth < 100 AND NOT EXISTS (
                       SELECT 1 FROM ingest.identities identity
                        WHERE identity.contact_id = log.source_contact_id)
            )
            SELECT up.id, max(up.upto), max(up.until) FROM up GROUP BY up.id
        $$
    """)
    op.execute("""
        CREATE FUNCTION crm.relay_talked(person bigint, written timestamptz)
        RETURNS TABLE (name text, contact_id uuid)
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
            IF crm.web_talked(key, written,
                              CASE WHEN listing.theirs_sent <= written + interval '2 minutes'
                                   THEN listing.theirs_sent
                                   WHEN listing.theirs_sent IS NOT NULL THEN written END) THEN
                RETURN QUERY SELECT listing.name, key;
            END IF;
        END;
        $$
    """)
    # One lapsed person a week: someone without a tier, a number of days or a date, whom the
    # other lists never show, with at least ten direct messages, three or more of them the
    # owner's, none for 90 days and nothing of theirs unanswered.
    # The pick is kept, so it is the same all week, and is not repeated for half a year.
    op.execute("""
        CREATE FUNCTION crm.reconnect(week_of date, at timestamptz) RETURNS uuid
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
        DECLARE
            chosen uuid;
            hidden boolean;
        BEGIN
            SELECT pick.contact_id, pick.dismissed INTO chosen, hidden
              FROM crm.reconnects pick WHERE pick.week = week_of;
            IF NOT FOUND THEN
                WITH history AS MATERIALIZED (
                    SELECT chats.contact_id, count(*) AS messages,
                           count(*) FILTER (WHERE message.from_me) AS mine
                      FROM ingest.web_person_chats(NULL) chats
                      JOIN ingest.conversations chat
                        ON chat.id = chats.conversation_id AND chat.type = 'direct' AND chat.enabled
                      JOIN ingest.messages message ON message.conversation_id = chat.id
                      LEFT JOIN ingest.identities author ON author.id = message.author_identity_id
                     WHERE message.erased_reason IS DISTINCT FROM 'remote'
                       AND (message.from_me OR author.contact_id = chats.contact_id)
                     GROUP BY chats.contact_id
                )
                SELECT listed.contact_id INTO chosen
                  FROM crm.follow_people() listed
                  JOIN history ON history.contact_id = listed.contact_id
                 WHERE listed.reachable AND NOT listed.ignored AND history.messages >= 10
                   AND history.mine >= 3 AND listed.waiting_since IS NULL
                   AND listed.tier IS NULL AND listed.cadence_days IS NULL
                   AND listed.next_on IS NULL
                   AND listed.last_theirs IS NOT NULL AND listed.last_mine IS NOT NULL
                   AND greatest(listed.last_theirs, listed.last_mine) < at - interval '2160 hours'
                   AND (listed.later_on IS NULL OR listed.later_on <= at::date)
                   AND NOT EXISTS (SELECT 1 FROM crm.reconnects past
                                    WHERE past.contact_id = listed.contact_id
                                      AND past.week > week_of - 182)
                 ORDER BY history.messages DESC, listed.contact_id LIMIT 1;
                IF chosen IS NULL THEN
                    RETURN NULL;
                END IF;
                PERFORM ingest.web_lock_contacts(ARRAY[chosen]);
                INSERT INTO crm.reconnects (week, contact_id)
                SELECT week_of, chosen
                 WHERE NOT EXISTS (SELECT 1 FROM core.purges purge
                                    WHERE chosen = ANY(purge.contact_ids))
                ON CONFLICT (week) DO NOTHING;
                SELECT pick.contact_id, pick.dismissed INTO chosen, hidden
                  FROM crm.reconnects pick WHERE pick.week = week_of;
                IF NOT FOUND THEN
                    RETURN NULL;
                END IF;
            END IF;
            IF hidden OR NOT EXISTS (
                SELECT 1 FROM crm.follow_people() listed
                 WHERE listed.contact_id = chosen AND listed.reachable AND NOT listed.ignored
                   AND listed.waiting_since IS NULL
                   AND greatest(listed.last_theirs, listed.last_mine) < at - interval '2160 hours'
            ) THEN
                RETURN NULL;
            END IF;
            RETURN chosen;
        END;
        $$
    """)
    op.execute("""
        CREATE FUNCTION crm.web_dismiss_reconnect(week_of date, contact_key uuid) RETURNS boolean
        LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
            WITH done AS (
                UPDATE crm.reconnects SET dismissed = true
                 WHERE week = week_of AND contact_id = contact_key
                RETURNING 1
            )
            SELECT EXISTS (SELECT 1 FROM done)
        $$
    """)
    # `skip N` for someone picked this week or last only leaves them out. It never answers a
    # message: a pick had none unanswered, so one that waits now came after the owner saw them.
    op.execute("""
        CREATE FUNCTION crm.relay_dismiss_reconnect(week_of date, person bigint)
        RETURNS TABLE (name text, waiting boolean)
        LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
            WITH done AS (
                UPDATE crm.reconnects pick SET dismissed = true
                  FROM crm.follow_ups kept
                 WHERE kept.ref = person AND pick.contact_id = kept.contact_id
                   AND pick.week >= week_of - 7 AND pick.week <= week_of AND NOT pick.dismissed
                RETURNING pick.contact_id
            )
            SELECT listed.name, listed.waiting_since IS NOT NULL
              FROM crm.follow_people() listed
             WHERE listed.contact_id IN (SELECT contact_id FROM done)
        $$
    """)
    for signature in (
        OWN, LISTED, CIRCLE, HELP, TALKED, LATER, SNOOZED, RELAY_TALKED, RECONNECT, DISMISS,
        RELAY_DISMISS, VIPS, NUMBER,
    ):  # fmt: skip
        op.execute(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC")
    _before(
        REQUEST,
        "DELETE FROM crm.follow_ups WHERE contact_id = ANY(scope.contact_ids);",
        "DELETE FROM crm.reconnects WHERE contact_id = ANY(scope.contact_ids);\n            ",
    )
    _before(
        ADVANCE,
        "DELETE FROM crm.follow_ups WHERE contact_id = ANY(people);",
        "DELETE FROM crm.reconnects WHERE contact_id = ANY(people);\n            ",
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
                'command.talked'))
    """)


def downgrade() -> None:
    raise RuntimeError("Revision 0040 needs a forward fix to preserve profiles and follow-ups")
