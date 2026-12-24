"""Let a purge see direct chats without an answer, and reactions lost with their message."""

from alembic import op
from sqlalchemy import text

revision = "0030"
down_revision = "0029"

ADVANCE = "core.advance_purge(integer)"
REQUEST = "core.web_request_purge(text, uuid, text)"


def _revise(signature: str, old: str, new: str) -> None:
    """Add to a stored function in place, which keeps its owner and grants."""
    query = text("SELECT pg_get_functiondef(CAST(:signature AS regprocedure))")
    definition = op.get_bind().execute(query, {"signature": signature}).scalar_one()
    if definition.count(old) != 1:
        raise RuntimeError(f"Unexpected definition of {signature}")
    op.execute(definition.replace(old, new))


def upgrade() -> None:
    # Who reacted in a conversation to a message that has lost its reactions since: two IDs.
    # Without it nothing would say that a purge of the conversation covers this person.
    op.execute("""
        CREATE TABLE ingest.former_reactors (
            conversation_id  uuid NOT NULL REFERENCES ingest.conversations ON DELETE CASCADE,
            identity_id      uuid NOT NULL REFERENCES ingest.identities ON DELETE CASCADE,
            PRIMARY KEY (conversation_id, identity_id)
        )
    """)
    op.execute("CREATE INDEX former_reactors_identity ON ingest.former_reactors (identity_id)")
    # A delete for everyone, retention and an import each drop reactions. When the message itself
    # goes, as in a purge, it is no longer there to join and nothing is kept. Identities are
    # locked in the order a purge locks them.
    op.execute("""
        CREATE FUNCTION ingest.keep_former_reactors() RETURNS trigger
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
        BEGIN
            INSERT INTO ingest.former_reactors (conversation_id, identity_id)
            SELECT DISTINCT message.conversation_id, identity.id
              FROM lost
              JOIN ingest.messages message ON message.id = lost.message_id
              JOIN ingest.identities identity ON identity.id =
                   CASE WHEN lost.author_key <> 'me' THEN lost.author_key::uuid END
             ORDER BY identity.id, message.conversation_id
            ON CONFLICT DO NOTHING;
            RETURN NULL;
        END;
        $$
    """)
    op.execute("REVOKE ALL ON FUNCTION ingest.keep_former_reactors() FROM PUBLIC")
    op.execute("""
        CREATE TRIGGER former_reactors AFTER DELETE ON ingest.reactions
            REFERENCING OLD TABLE AS lost
            FOR EACH STATEMENT EXECUTE FUNCTION ingest.keep_former_reactors()
    """)
    # The ID of a Signal chat names the other person, who may never have written there.
    _revise(
        REQUEST,
        "WHERE message.conversation_id = target AND reaction.author_key <> 'me');",
        """WHERE message.conversation_id = target AND reaction.author_key <> 'me'
                    UNION
                    SELECT identity_id FROM ingest.former_reactors
                     WHERE conversation_id = target
                    UNION
                    SELECT identity.id FROM ingest.identities identity
                      JOIN ingest.conversations chat ON chat.channel = identity.channel
                       AND chat.external_id = identity.value
                     WHERE chat.id = target AND chat.type = 'direct');""",
    )
    _revise(
        ADVANCE,
        """SELECT identity_id FROM knowledge.candidates
                 WHERE identity_id = ANY(purge.member_ids));""",
        """SELECT identity_id FROM knowledge.candidates
                 WHERE identity_id = ANY(purge.member_ids)
                UNION
                SELECT identity_id FROM ingest.former_reactors
                 WHERE identity_id = ANY(purge.member_ids)
                UNION
                SELECT identity.id FROM ingest.identities identity
                  JOIN ingest.conversations chat ON chat.channel = identity.channel
                   AND chat.external_id = identity.value
                 WHERE identity.id = ANY(purge.member_ids) AND chat.type = 'direct');""",
    )


def downgrade() -> None:
    raise RuntimeError("Revision 0030 needs a forward fix to preserve who reacted where")
