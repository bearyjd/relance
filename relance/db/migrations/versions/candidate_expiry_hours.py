"""Count the 30 day review window of a candidate in hours, whatever time zone the caller sets."""

from alembic import op
from sqlalchemy import text

revision = "0035"
down_revision = "0034"

SIGNATURES = (
    "knowledge.decide_candidate(uuid, bigint, text, bigint, text, text)",
    "relay.pending_candidates(timestamptz)",
)


def upgrade() -> None:
    # PostgreSQL subtracts '30 days' on the calendar of the session time zone. A clock change moves
    # the result by an hour, and a caller who sets a made-up zone can move it by days.
    # Each function is changed in place, which keeps its owner, grants and search path.
    query = text("SELECT pg_get_functiondef(CAST(:signature AS regprocedure))")
    for signature in SIGNATURES:
        definition = op.get_bind().execute(query, {"signature": signature}).scalar_one()
        if definition.count("interval '30 days'") != 1:
            raise RuntimeError(f"Unexpected definition of {signature}")
        op.execute(definition.replace("interval '30 days'", "interval '720 hours'"))


def downgrade() -> None:
    raise RuntimeError("Revision 0035 needs a forward fix")
