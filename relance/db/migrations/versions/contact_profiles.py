"""Let the owner keep a networking profile about a person: value, company, when to reach out.

Every field is the owner's own text or choice. A profile belongs to one contact record and is never
copied or moved, so undoing a merge finds it unchanged. A purge deletes it.
"""

from alembic import op
from sqlalchemy import text

revision = "0038"
down_revision = "0037"

CHATS = "ingest.web_person_chats(uuid)"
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
    # No foreign key: schemas are not linked, as for crm.contact_prefs.
    op.execute("""
        CREATE TABLE crm.contact_profiles (
            contact_id    uuid PRIMARY KEY,
            tier          smallint CHECK (tier BETWEEN 1 AND 3),
            company       text NOT NULL DEFAULT '' CHECK (char_length(company) <= 200),
            role          text NOT NULL DEFAULT '' CHECK (char_length(role) <= 200),
            met           text NOT NULL DEFAULT '' CHECK (char_length(met) <= 500),
            tags          text[] NOT NULL DEFAULT '{}'
                          CHECK (cardinality(tags) <= 20 AND char_length(array_to_string(tags, ''))
                                 <= 800),
            notes         text NOT NULL DEFAULT '' CHECK (char_length(notes) <= 4000),
            cadence_days  integer CHECK (cadence_days BETWEEN 1 AND 3650),
            next_on       date,
            updated_at    timestamptz NOT NULL DEFAULT now()
        )
    """)
    # The enabled conversations of each person, or of one: those they wrote in, and the direct
    # chat named after them, where perhaps only the owner has written. The web role cannot read
    # identity values itself. `authored` is what the VIP setting and notes ask for.
    op.execute("""
        CREATE FUNCTION ingest.web_person_chats(only_contact uuid)
        RETURNS TABLE (contact_id uuid, conversation_id uuid, authored boolean)
        LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
            SELECT found.contact_id, found.conversation_id, bool_or(found.authored)
              FROM (
                SELECT identity.contact_id, chat.id AS conversation_id, true AS authored
                  FROM ingest.identities identity
                  JOIN ingest.messages message ON message.author_identity_id = identity.id
                  JOIN ingest.conversations chat
                    ON chat.id = message.conversation_id AND chat.enabled
                 WHERE only_contact IS NULL OR identity.contact_id = only_contact
                UNION ALL
                SELECT identity.contact_id, chat.id, false
                  FROM ingest.identities identity
                  JOIN ingest.conversations chat
                    ON chat.type = 'direct' AND chat.enabled
                   AND chat.channel = identity.channel AND chat.external_id = identity.value
                 WHERE (only_contact IS NULL OR identity.contact_id = only_contact)
                   AND EXISTS (SELECT 1 FROM ingest.messages message
                                WHERE message.conversation_id = chat.id)
              ) found
             GROUP BY found.contact_id, found.conversation_id
        $$
    """)
    # The contact row is locked first, as a purge request locks it, so neither passes the other.
    op.execute("""
        CREATE FUNCTION crm.web_save_profile(
            contact_key uuid, new_tier integer, new_company text, new_role text, new_met text,
            new_tags text[], new_notes text, new_cadence integer, new_next date
        ) RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER
        SET search_path = pg_catalog, pg_temp AS $$
        BEGIN
            PERFORM ingest.web_lock_contacts(ARRAY[contact_key]);
            IF NOT EXISTS (SELECT 1 FROM ingest.contacts
                            WHERE id = contact_key AND display_name <> '')
               OR EXISTS (SELECT 1 FROM core.purges purge
                           WHERE contact_key = ANY(purge.contact_ids)) THEN
                RETURN false;
            END IF;
            -- Only someone the page can show: in an enabled conversation, or with a profile,
            -- their own or one of a contact merged into them.
            IF NOT EXISTS (SELECT 1 FROM ingest.web_person_chats(contact_key))
               AND NOT EXISTS (
                   WITH RECURSIVE person(id) AS (
                       SELECT contact_key
                       UNION
                       SELECT log.source_contact_id FROM ingest.merge_log log
                         JOIN person ON person.id = log.target_contact_id
                        WHERE log.undone_at IS NULL
                   )
                   SELECT 1 FROM crm.contact_profiles profile JOIN person
                       ON person.id = profile.contact_id) THEN
                RETURN false;
            END IF;
            INSERT INTO crm.contact_profiles AS profile
                (contact_id, tier, company, role, met, tags, notes, cadence_days, next_on)
            VALUES (contact_key, new_tier, new_company, new_role, new_met, new_tags, new_notes,
                    new_cadence, new_next)
            ON CONFLICT (contact_id) DO UPDATE SET
                tier = EXCLUDED.tier, company = EXCLUDED.company, role = EXCLUDED.role,
                met = EXCLUDED.met, tags = EXCLUDED.tags, notes = EXCLUDED.notes,
                cadence_days = EXCLUDED.cadence_days, next_on = EXCLUDED.next_on,
                updated_at = now();
            RETURN true;
        END;
        $$
    """)
    # Until now someone the owner wrote to, who never wrote, had a chat and no contact.
    op.execute("""
        WITH missing AS (
            SELECT chat.external_id, chat.title, gen_random_uuid() AS contact_id
              FROM ingest.conversations chat
             WHERE chat.channel = 'signal' AND chat.type = 'direct' AND chat.enabled
               AND NOT chat.purging
               AND NOT EXISTS (
                   SELECT 1 FROM ingest.identities identity
                    WHERE identity.channel = 'signal' AND identity.kind = 'aci'
                      AND identity.value = chat.external_id)
        ), added AS (
            INSERT INTO ingest.contacts (id, display_name)
            SELECT contact_id,
                   CASE WHEN title IN ('', 'New chat') THEN 'Signal contact' ELSE title END
              FROM missing
        )
        INSERT INTO ingest.identities (id, contact_id, channel, kind, value)
        SELECT gen_random_uuid(), contact_id, 'signal', 'aci', external_id FROM missing
    """)
    for signature in (CHATS, SAVE):
        op.execute(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC")
    # A purge of a contact forgets the profile at once, like the other things only the owner
    # asked about. The last step also covers people who go with a purged conversation.
    _revise(
        REQUEST,
        "DELETE FROM ingest.signal_numbers WHERE identity_id = ANY(scope.identity_ids);",
        "DELETE FROM crm.contact_profiles WHERE contact_id = ANY(scope.contact_ids);\n            ",
    )
    _revise(
        ADVANCE,
        "DELETE FROM crm.contact_prefs WHERE contact_id = ANY(people);",
        "DELETE FROM crm.contact_profiles WHERE contact_id = ANY(people);\n            ",
    )


def downgrade() -> None:
    raise RuntimeError("Revision 0038 needs a forward fix to preserve contact profiles")
