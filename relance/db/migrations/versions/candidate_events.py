"""Record knowledge candidate transitions without copying source text."""

from alembic import op

revision = "0005"
down_revision = "0004"


def upgrade() -> None:
    op.execute("""
        CREATE TABLE knowledge.candidate_events (
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            candidate_id uuid NOT NULL REFERENCES knowledge.candidates ON DELETE CASCADE,
            actor text NOT NULL CHECK (actor IN ('user', 'pipeline', 'system')),
            event text NOT NULL,
            from_status text,
            to_status text,
            at timestamptz NOT NULL DEFAULT now()
        )
    """)
    op.execute("CREATE INDEX candidate_events_candidate ON knowledge.candidate_events (candidate_id)")


def downgrade() -> None:
    raise RuntimeError("Revision 0005 requires a compatible forward fix to preserve candidate events")
