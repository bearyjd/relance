"""Give legacy offers a quote digest where their exact revision is known."""

from alembic import op

revision = "0013"
down_revision = "0012"

# Only proposals insert citation rows, and each insert records one offer. A single offer for a
# message and edit time that matches a current versioned citation came from that citation, so
# its quote metadata is known. Other legacy offers keep a null digest and match on edit time.
BACKFILL = """
    UPDATE knowledge.candidate_offers offer
       SET quote_digest = knowledge.quote_digest(
               citation.source_quote_author_key, citation.source_quote_ts_ms)
      FROM knowledge.candidate_sources citation
     WHERE offer.quote_digest IS NULL
       AND citation.candidate_id = offer.candidate_id
       AND citation.message_id = offer.message_id
       AND citation.source_version_set
       AND citation.source_edited_at IS NOT DISTINCT FROM offer.source_edited_at
       AND (
           SELECT count(*) FROM knowledge.candidate_offers twin
            WHERE twin.candidate_id = offer.candidate_id
              AND twin.message_id = offer.message_id
              AND twin.source_edited_at IS NOT DISTINCT FROM offer.source_edited_at
       ) = 1
"""


def upgrade() -> None:
    op.execute(BACKFILL)


def downgrade() -> None:
    raise RuntimeError("Revision 0013 needs a forward fix to preserve offered revisions")
