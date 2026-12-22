"""Remember the merge suggestions the owner dismissed."""

from alembic import op

revision = "0019"
down_revision = "0018"


def upgrade() -> None:
    # Identity pairs, not contacts: a dismissal has to survive later merges and their undo.
    # A purged identity takes its dismissals with it.
    op.execute("""
        CREATE TABLE ingest.merge_dismissals (
            first_identity_id   uuid NOT NULL REFERENCES ingest.identities ON DELETE CASCADE,
            second_identity_id  uuid NOT NULL REFERENCES ingest.identities ON DELETE CASCADE,
            dismissed_at        timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (first_identity_id, second_identity_id),
            CHECK (first_identity_id < second_identity_id)
        )
    """)


def downgrade() -> None:
    raise RuntimeError("Revision 0019 needs a forward fix to preserve dismissed suggestions")
