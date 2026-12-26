"""Let the audit log take entries through checked functions, and nothing else from a service."""

from alembic import op
from sqlalchemy import text

revision = "0031"
down_revision = "0030"

SIGNATURES = (
    "core.append_audit(text, uuid, jsonb)",
    "core.relay_audit_command(text)",
)
REQUEST = "core.web_request_purge(text, uuid, text)"


def upgrade() -> None:
    # Whoever writes an entry, it can hold only a known action, an ID, and the counts or flags of
    # that action, each under its fixed name: a free name could hold a person's. The text form of
    # jsonb is canonical, so one pattern covers names, types and size. Seven digits are fewer than
    # any full phone number has. Failed sign-ins are capped for each detail, so only two may exist.
    op.execute(r"""
        ALTER TABLE core.audit_log
            ADD CONSTRAINT audit_log_actor CHECK (actor IN ('owner', 'unknown')),
            ADD CONSTRAINT audit_log_action CHECK (action IN (
                'login.succeeded', 'login.failed',
                'conversation.enabled', 'conversation.disabled', 'conversation.knowledge_set',
                'conversation.imported', 'conversation.purge_requested',
                'contact.merged', 'contact.merge_undone', 'contact.vip_set',
                'contact.purge_requested',
                'command.done', 'command.snooze', 'command.why', 'command.who', 'command.open',
                'command.digest', 'command.approve', 'command.reject', 'command.note',
                'command.find', 'command.ignore', 'command.draft')),
            ADD CONSTRAINT audit_log_object CHECK (
                CASE WHEN split_part(action, '.', 1) IN ('conversation', 'contact')
                     THEN object_id IS NOT NULL
                          AND object_type IS NOT DISTINCT FROM split_part(action, '.', 1)
                     ELSE object_id IS NULL AND object_type IS NULL
                END),
            ADD CONSTRAINT audit_log_detail CHECK (detail::text ~ ('^\{' || CASE
                WHEN action IN ('login.succeeded', 'login.failed')
                    THEN '"known_browser": (true|false)'
                WHEN action IN ('conversation.enabled', 'conversation.knowledge_set')
                    THEN '"knowledge": (true|false)'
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
    op.execute(
        "CREATE INDEX audit_log_login_failures ON core.audit_log (id) WHERE action = 'login.failed'"
    )
    # Runs in the caller's transaction, so an action that rolls back takes its entry with it.
    # Anyone who reaches the login page can cause a failure, so those alone are bounded: 20 a day
    # for each kind of browser, and the newest 1000 in all. The web role must not escape the cap, or
    # it could push out genuine failures: hence the isolation check, and the time of the call
    # instead of the time its transaction began.
    op.execute("""
        CREATE FUNCTION core.append_audit(event text, object_key uuid, counts jsonb) RETURNS void
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
        BEGIN
            IF event = 'login.failed' THEN
                -- An older snapshot would not count the failures recorded since.
                IF current_setting('transaction_isolation') <> 'read committed' THEN
                    RAISE EXCEPTION 'Recording a failed sign-in requires read committed isolation';
                END IF;
                PERFORM pg_advisory_xact_lock(72, 4);
                -- A time ahead of now is left out: a corrected clock must not silence failures.
                -- Hours, because the length of '1 day' depends on the time zone the caller sets.
                IF (SELECT count(*) FROM core.audit_log entry
                     WHERE entry.action = 'login.failed' AND entry.detail = counts
                       AND entry.at BETWEEN clock_timestamp() - interval '24 hours'
                                        AND clock_timestamp()) >= 20 THEN
                    RETURN;
                END IF;
                DELETE FROM core.audit_log entry
                 WHERE entry.action = 'login.failed' AND entry.id <= (
                    SELECT older.id FROM core.audit_log older
                     WHERE older.action = 'login.failed'
                     ORDER BY older.id DESC OFFSET 999 LIMIT 1);
            END IF;
            INSERT INTO core.audit_log (at, actor, action, object_type, object_id, detail)
            VALUES (clock_timestamp(),
                    CASE WHEN event = 'login.failed' THEN 'unknown' ELSE 'owner' END, event,
                    CASE WHEN object_key IS NOT NULL THEN split_part(event, '.', 1) END,
                    object_key, counts);
        END;
        $$
    """)
    # All the relay may record: that one command ran.
    op.execute("""
        CREATE FUNCTION core.relay_audit_command(verb text) RETURNS void
        LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
            SELECT core.append_audit('command.' || verb, NULL, '{}')
        $$
    """)
    # A purge records its own request, so no caller can ask for one without an entry. The function
    # is changed in place, which keeps its owner and grants.
    query = text("SELECT pg_get_functiondef(CAST(:signature AS regprocedure))")
    definition = op.get_bind().execute(query, {"signature": REQUEST}).scalar_one()
    accepted = "RETURN 'accepted';"
    if definition.count(accepted) != 1:
        raise RuntimeError(f"Unexpected definition of {REQUEST}")
    op.execute(
        definition.replace(
            accepted,
            """PERFORM core.append_audit(target_kind || '.purge_requested', target,
                jsonb_build_object('contacts', cardinality(scope.contact_ids),
                                   'conversations', cardinality(scope.conversation_ids)));
            RETURN 'accepted';""",
        )
    )
    for signature in SIGNATURES:
        op.execute(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC")
    # A search path that leaves out pg_temp looks there first for types and tables. A service could
    # so put its own "uuid" in the way of a cast, and run its own code as the owner of the log.
    # Helpers count too: called by a function with the owner's rights, they run with them.
    op.execute("""
        DO $$
        DECLARE
            routine regprocedure;
        BEGIN
            FOR routine IN
                SELECT entry.oid FROM pg_catalog.pg_proc entry
                 WHERE entry.pronamespace IN (
                           SELECT oid FROM pg_catalog.pg_namespace
                            WHERE nspname IN ('core', 'ingest', 'crm', 'knowledge', 'relay'))
                   AND 'search_path=pg_catalog' = ANY(entry.proconfig)
            LOOP
                EXECUTE format('ALTER FUNCTION %s SET search_path = pg_catalog, pg_temp', routine);
            END LOOP;
        END;
        $$
    """)


def downgrade() -> None:
    raise RuntimeError("Revision 0031 needs a forward fix to preserve the audit log")
