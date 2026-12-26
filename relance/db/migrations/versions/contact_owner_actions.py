"""Restrict the browser to scoped VIP changes and atomic manual contact notes."""

from alembic import op

revision = "0009"
down_revision = "0008"


def upgrade() -> None:
    op.execute("""
        CREATE FUNCTION ingest.web_lock_contacts(contact_keys uuid[]) RETURNS void
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
        BEGIN
            IF cardinality(contact_keys) > 101 THEN
                RAISE EXCEPTION 'Too many contacts';
            END IF;
            PERFORM id FROM ingest.contacts
             WHERE id = ANY(contact_keys) ORDER BY id FOR SHARE;
        END;
        $$
    """)
    op.execute("REVOKE ALL ON FUNCTION ingest.web_lock_contacts(uuid[]) FROM PUBLIC")
    op.execute("""
        CREATE FUNCTION ingest.web_contact_visible(contact_key uuid, scope_key uuid)
        RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
        BEGIN
            PERFORM ingest.web_lock_contacts(ARRAY[contact_key]);
            PERFORM conversation.id FROM ingest.conversations conversation
             WHERE conversation.enabled
               AND (scope_key IS NULL OR conversation.id = scope_key)
               AND EXISTS (
                   SELECT 1 FROM ingest.identities identity
                   JOIN ingest.messages source ON source.author_identity_id = identity.id
                    WHERE identity.contact_id = contact_key
                      AND source.conversation_id = conversation.id
               )
             ORDER BY conversation.id LIMIT 1 FOR SHARE OF conversation;
            RETURN FOUND;
        END;
        $$
    """)
    op.execute("REVOKE ALL ON FUNCTION ingest.web_contact_visible(uuid, uuid) FROM PUBLIC")
    op.execute("""
        CREATE FUNCTION crm.web_set_vip(contact_key uuid, enabled boolean) RETURNS boolean
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
        BEGIN
            IF NOT ingest.web_contact_visible(contact_key, NULL) THEN
                RETURN false;
            END IF;
            INSERT INTO crm.contact_prefs (contact_id, vip) VALUES (contact_key, enabled)
            ON CONFLICT (contact_id) DO UPDATE SET vip = EXCLUDED.vip;
            RETURN true;
        END;
        $$
    """)
    op.execute("REVOKE ALL ON FUNCTION crm.web_set_vip(uuid, boolean) FROM PUBLIC")
    op.execute("""
        CREATE FUNCTION knowledge.web_add_contact_note(
            contact_key uuid, scope_key uuid, title text, memo text
        ) RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
        DECLARE
            note_key uuid;
        BEGIN
            IF scope_key IS NULL OR title IS NULL OR memo IS NULL
               OR char_length(btrim(title)) NOT BETWEEN 1 AND 200
               OR char_length(btrim(memo)) NOT BETWEEN 1 AND 4000 THEN
                RAISE EXCEPTION 'Invalid contact note' USING ERRCODE = '22023';
            END IF;
            IF NOT ingest.web_contact_visible(contact_key, scope_key) THEN
                RETURN false;
            END IF;
            INSERT INTO knowledge.notes (contact_id, conversation_id, origin, subject, body)
                VALUES (contact_key, scope_key, 'web', btrim(title), btrim(memo))
                RETURNING id INTO note_key;
            INSERT INTO knowledge.sink_deliveries (note_id, sink, op)
                VALUES (note_key, 'vault', 'upsert');
            RETURN true;
        END;
        $$
    """)
    op.execute(
        "REVOKE ALL ON FUNCTION knowledge.web_add_contact_note(uuid, uuid, text, text) FROM PUBLIC"
    )


def downgrade() -> None:
    raise RuntimeError("Revision 0009 needs a forward fix to preserve contact note access rules")
