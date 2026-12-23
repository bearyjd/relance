"""Let the audit log take entries through checked functions, and nothing else from a service."""

from alembic import op

revision = "0025"
down_revision = "0024"

SIGNATURES = (
    "core.append_audit(text, uuid, jsonb)",
    "core.relay_audit_command(text)",
)


def upgrade() -> None:
    # Whoever writes an entry, it can hold only a known action, an ID, and small counts or flags.
    # Ten million is below every full phone number. Purge is listed for when it is built.
    op.execute("""
        ALTER TABLE core.audit_log
            ADD CONSTRAINT audit_log_actor CHECK (actor IN ('owner', 'unknown')),
            ADD CONSTRAINT audit_log_action CHECK (action IN (
                'login.succeeded', 'login.failed',
                'conversation.enabled', 'conversation.disabled', 'conversation.knowledge_set',
                'conversation.imported', 'conversation.purged',
                'contact.merged', 'contact.merge_undone', 'contact.vip_set', 'contact.purged',
                'command.done', 'command.snooze', 'command.why', 'command.who', 'command.open',
                'command.digest', 'command.approve', 'command.reject', 'command.note',
                'command.find', 'command.ignore')),
            ADD CONSTRAINT audit_log_object CHECK (
                CASE WHEN split_part(action, '.', 1) IN ('conversation', 'contact')
                     THEN object_id IS NOT NULL
                          AND object_type IS NOT DISTINCT FROM split_part(action, '.', 1)
                     ELSE object_id IS NULL AND object_type IS NULL
                END),
            ADD CONSTRAINT audit_log_detail CHECK (
                jsonb_typeof(detail) = 'object' AND NOT jsonb_path_exists(detail,
                    'strict $.keyvalue() ? (
                        !(@.key like_regex "^[a-z_]{1,24}$") ||
                        !(@.value.type() == "boolean" || (
                            @.value.type() == "number" && @.value >= 0 &&
                            @.value < 10000000 && @.value.floor() == @.value))
                    )'))
    """)
    op.execute(
        "CREATE INDEX audit_log_login_failures ON core.audit_log (id) WHERE action = 'login.failed'"
    )
    # Runs in the caller's transaction, so an action that rolls back takes its entry with it.
    # Anyone who reaches the login page can cause a failure, so those alone are bounded: 20 a day
    # for each kind of browser, and the newest 1000 in all.
    op.execute("""
        CREATE FUNCTION core.append_audit(event text, object_key uuid, counts jsonb) RETURNS void
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
        BEGIN
            IF event = 'login.failed' THEN
                PERFORM pg_advisory_xact_lock(72, 4);
                -- A time ahead of now is left out: a corrected clock must not silence failures.
                IF (SELECT count(*) FROM core.audit_log entry
                     WHERE entry.action = 'login.failed' AND entry.detail = counts
                       AND entry.at BETWEEN clock_timestamp() - interval '1 day'
                                        AND clock_timestamp()) >= 20 THEN
                    RETURN;
                END IF;
                DELETE FROM core.audit_log entry
                 WHERE entry.action = 'login.failed' AND entry.id <= (
                    SELECT older.id FROM core.audit_log older
                     WHERE older.action = 'login.failed'
                     ORDER BY older.id DESC OFFSET 999 LIMIT 1);
            END IF;
            INSERT INTO core.audit_log (actor, action, object_type, object_id, detail)
            VALUES (CASE WHEN event = 'login.failed' THEN 'unknown' ELSE 'owner' END, event,
                    CASE WHEN object_key IS NOT NULL THEN split_part(event, '.', 1) END,
                    object_key, counts);
        END;
        $$
    """)
    # All the relay may record: that one command ran.
    op.execute("""
        CREATE FUNCTION core.relay_audit_command(verb text) RETURNS void
        LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog AS $$
            SELECT core.append_audit('command.' || verb, NULL, '{}')
        $$
    """)
    for signature in SIGNATURES:
        op.execute(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC")


def downgrade() -> None:
    raise RuntimeError("Revision 0025 needs a forward fix to preserve the audit log")
