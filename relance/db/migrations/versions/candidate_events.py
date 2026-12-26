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
    op.execute(
        "CREATE INDEX candidate_events_candidate ON knowledge.candidate_events (candidate_id)"
    )
    # A legacy candidate-origin note without explicit scope inherits its candidate's conversation.
    # A note that already has its own conversation never changes ownership here.
    op.execute("""
        UPDATE knowledge.notes note SET conversation_id = candidate.conversation_id
          FROM knowledge.candidates candidate
         WHERE note.origin = 'candidate' AND note.conversation_id IS NULL
           AND note.candidate_id = candidate.id
    """)
    op.execute("""
        ALTER TABLE knowledge.notes ADD CONSTRAINT candidate_note_scope
        CHECK (origin <> 'candidate' OR (candidate_id IS NOT NULL AND conversation_id IS NOT NULL))
        NOT VALID
    """)
    op.execute("""
        ALTER TABLE knowledge.candidates ADD CONSTRAINT candidate_id_conversation_unique
        UNIQUE (id, conversation_id)
    """)
    op.execute("""
        ALTER TABLE knowledge.notes ADD CONSTRAINT note_candidate_conversation
        FOREIGN KEY (candidate_id, conversation_id)
        REFERENCES knowledge.candidates (id, conversation_id) ON DELETE CASCADE NOT VALID
    """)


def downgrade() -> None:
    raise RuntimeError("Revision 0005 needs a forward fix to preserve candidate events")
