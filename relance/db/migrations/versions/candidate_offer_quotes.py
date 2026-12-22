"""Record the quote metadata of each offered revision as a digest."""

from alembic import op

revision = "0012"
down_revision = "0011"


def upgrade() -> None:
    # Offers recorded before this revision keep a null digest and match on edit time alone.
    op.execute("ALTER TABLE knowledge.candidate_offers ADD COLUMN quote_digest text")
    op.execute("""
        CREATE FUNCTION knowledge.quote_digest(author text, quoted_at bigint) RETURNS text
        LANGUAGE sql STABLE SET search_path = pg_catalog AS $$
            SELECT encode(sha256(convert_to(
                jsonb_build_array(author, quoted_at)::text, 'UTF8')), 'hex')
        $$
    """)
    op.execute("""
        CREATE OR REPLACE FUNCTION knowledge.record_candidate_offer() RETURNS trigger
        LANGUAGE plpgsql SET search_path = pg_catalog AS $$
        BEGIN
            INSERT INTO knowledge.candidate_offers
                (candidate_id, message_id, source_edited_at, quote_digest)
            VALUES (NEW.candidate_id, NEW.message_id, NEW.source_edited_at,
                    knowledge.quote_digest(NEW.source_quote_author_key, NEW.source_quote_ts_ms));
            RETURN NEW;
        END;
        $$
    """)


def downgrade() -> None:
    raise RuntimeError("Revision 0012 needs a forward fix to preserve offered revisions")
