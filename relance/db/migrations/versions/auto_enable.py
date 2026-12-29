"""Let the owner switch on every Signal chat at its first message.

Ingest may not add a conversation. It may ask this function to, which does so only while the owner's
switch is on, never for a chat that already has a row (so a switched-off chat stays off), and never
for a chat that was purged.
"""

from alembic import op

revision = "0037"
down_revision = "0036"

FUNCTIONS = (
    "ingest.auto_enable_chat(text, text, text)",
    "ingest.remember_purged_chat()",
)


def upgrade() -> None:
    # A row means the switch is on.
    op.execute("""
        CREATE TABLE ingest.auto_enable (
            one    boolean PRIMARY KEY DEFAULT true CHECK (one),
            since  timestamptz NOT NULL DEFAULT now()
        )
    """)
    # A digest of the chat's Signal ID: enough to refuse it, and not to say who it was.
    op.execute("""
        CREATE TABLE ingest.purged_chats (
            key_sha256  text PRIMARY KEY CHECK (key_sha256 ~ '^[0-9a-f]{64}$')
        )
    """)
    op.execute("""
        CREATE FUNCTION ingest.remember_purged_chat() RETURNS trigger
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
        BEGIN
            INSERT INTO ingest.purged_chats
            VALUES (encode(sha256(convert_to(OLD.external_id, 'UTF8')), 'hex'))
            ON CONFLICT DO NOTHING;
            RETURN NEW;
        END;
        $$
    """)
    # A purge replaces the Signal ID before it deletes the row.
    op.execute("""
        CREATE TRIGGER conversation_purge_remembered
        BEFORE UPDATE OF purging ON ingest.conversations
        FOR EACH ROW WHEN (NEW.purging AND NOT OLD.purging AND OLD.channel = 'signal')
        EXECUTE FUNCTION ingest.remember_purged_chat()
    """)
    op.execute("""
        CREATE FUNCTION ingest.auto_enable_chat(kind text, external text, name text)
        RETURNS uuid
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
        DECLARE
            added uuid;
        BEGIN
            -- The lock makes switching off wait for a chat being added.
            PERFORM 1 FROM ingest.auto_enable FOR SHARE;
            IF NOT FOUND OR kind NOT IN ('direct', 'group')
               OR external IS NULL OR length(external) NOT BETWEEN 1 AND 100 THEN
                RETURN NULL;
            END IF;
            IF EXISTS (SELECT 1 FROM ingest.purged_chats
                        WHERE key_sha256 = encode(sha256(convert_to(external, 'UTF8')), 'hex')) THEN
                RETURN NULL;
            END IF;
            INSERT INTO ingest.conversations
                (channel, external_id, type, title, enabled, knowledge_enabled, enabled_at)
            VALUES ('signal', external, kind,
                    coalesce(nullif(left(name, 200), ''), 'New chat'), true, false, now())
            ON CONFLICT (channel, external_id) DO NOTHING
            RETURNING id INTO added;
            -- A purge that committed while the insert waited for its old row is seen only now.
            IF added IS NOT NULL AND EXISTS (
                SELECT 1 FROM ingest.purged_chats
                 WHERE key_sha256 = encode(sha256(convert_to(external, 'UTF8')), 'hex')) THEN
                DELETE FROM ingest.conversations WHERE id = added;
                RETURN NULL;
            END IF;
            IF added IS NOT NULL THEN
                PERFORM core.append_audit('conversation.enabled', added, '{"knowledge": false}');
            END IF;
            RETURN added;
        END;
        $$
    """)
    for signature in FUNCTIONS:
        op.execute(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC")
    # The switch itself is logged.
    op.execute(r"""
        ALTER TABLE core.audit_log
            DROP CONSTRAINT audit_log_action,
            DROP CONSTRAINT audit_log_detail,
            ADD CONSTRAINT audit_log_action CHECK (action IN (
                'login.succeeded', 'login.failed',
                'conversation.enabled', 'conversation.disabled', 'conversation.knowledge_set',
                'conversation.imported', 'conversation.purge_requested',
                'contact.merged', 'contact.merge_undone', 'contact.vip_set',
                'contact.purge_requested', 'settings.new_chats',
                'command.done', 'command.snooze', 'command.why', 'command.who', 'command.open',
                'command.digest', 'command.approve', 'command.reject', 'command.note',
                'command.find', 'command.ignore', 'command.draft')),
            ADD CONSTRAINT audit_log_detail CHECK (detail::text ~ ('^\{' || CASE
                WHEN action IN ('login.succeeded', 'login.failed')
                    THEN '"known_browser": (true|false)'
                WHEN action IN ('conversation.enabled', 'conversation.knowledge_set')
                    THEN '"knowledge": (true|false)'
                WHEN action = 'settings.new_chats'
                    THEN '"enabled": (true|false)'
                WHEN action = 'conversation.imported'
                    THEN '"added": [0-9]{1,7}, "erased": [0-9]{1,7}, "skipped": [0-9]{1,7}'
                WHEN action IN ('contact.merged', 'contact.merge_undone')
                    THEN '"merge": [0-9]{1,7}'
                WHEN action = 'contact.vip_set'
                    THEN '"vip": (true|false)'
                WHEN action IN ('contact.purge_requested', 'conversation.purge_requested')
                    THEN '"contacts": [0-9]{1,7}, "conversations": [0-9]{1,7}'
                ELSE ''
            END || '\}$'))
    """)


def downgrade() -> None:
    raise RuntimeError(
        "Revision 0037 needs a forward fix to preserve the switch and the purged list"
    )
