"""Count model calls per day, and tell the relay when a draft was refused for that reason."""

from alembic import op

revision = "0034"
down_revision = "0033"


def upgrade() -> None:
    # One row, created here. No service role may add or remove one, so none can start again at zero
    # by losing it.
    # core.llm_calls is a list with details of each call, which nothing writes yet. Counting its
    # rows would need the same lock and a scan.
    op.execute("""
        CREATE TABLE core.model_calls (
            id     boolean PRIMARY KEY DEFAULT true CHECK (id),
            day    date NOT NULL DEFAULT '2000-01-01',
            calls  integer NOT NULL DEFAULT 0 CHECK (calls >= 0),
            -- The day that was replaced when the clock went back, until a new day starts.
            later_day date CHECK (later_day > day)
        )
    """)
    op.execute("INSERT INTO core.model_calls DEFAULT VALUES")
    op.execute("""
        ALTER TABLE relay.drafts ADD COLUMN over_budget boolean NOT NULL DEFAULT false,
            ADD CHECK (NOT over_budget OR (done AND body IS NULL))
    """)
    # Answer a request without a draft because no call is left. It reads and stores no text, so
    # it needs none of the locks that relay.finish_draft takes.
    op.execute("""
        CREATE FUNCTION relay.refuse_draft(draft_id uuid) RETURNS void
        LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
            UPDATE relay.drafts draft SET done = true, over_budget = true
             WHERE draft.id = draft_id AND NOT draft.done
        $$
    """)
    # As before, with the reason as one more column.
    op.execute("DROP FUNCTION relay.take_draft()")
    op.execute("""
        CREATE FUNCTION relay.take_draft()
        RETURNS TABLE (ref bigint, channel text, version text, reply text, over_budget boolean)
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
        DECLARE
            chosen record;
        BEGIN
            IF current_setting('transaction_isolation') <> 'read committed' THEN
                RAISE EXCEPTION 'Invalid draft read' USING ERRCODE = '22023';
            END IF;
            SELECT draft.id, draft.conversation_id, draft.item_id INTO chosen
              FROM relay.drafts draft WHERE draft.done OR NOT relay.draft_current(draft)
             ORDER BY draft.created_at, draft.id LIMIT 1;
            IF NOT FOUND THEN
                RETURN;
            END IF;
            PERFORM 1 FROM ingest.conversations conversation
             WHERE conversation.id = chosen.conversation_id FOR SHARE;
            PERFORM 1 FROM crm.items item WHERE item.id = chosen.item_id FOR SHARE;
            RETURN QUERY DELETE FROM relay.drafts draft WHERE draft.id = chosen.id
                RETURNING draft.item_ref,
                    (SELECT item.channel FROM crm.items item WHERE item.id = draft.item_id),
                    draft.version, CASE WHEN relay.draft_current(draft) THEN draft.body END,
                    draft.over_budget;
        END;
        $$
    """)
    for signature in ("relay.refuse_draft(uuid)", "relay.take_draft()"):
        op.execute(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC")


def downgrade() -> None:
    raise RuntimeError("Revision 0034 needs a forward fix to preserve the count of model calls")
