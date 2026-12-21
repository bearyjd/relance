"""Owner search over derived text and one enabled conversation's encrypted messages."""

from dataclasses import dataclass, field
from time import monotonic
from uuid import UUID

import psycopg
from psycopg.rows import DictRow, dict_row

from relance.db.fields import FieldProtector

MAX_TERM = 160
MAX_RESULTS = 50
MAX_MESSAGE_SCAN = 20_000
MAX_MESSAGE_SCAN_SECONDS = 4


class SearchUnavailable(LookupError):
    """The requested conversation is absent or disabled."""


def normalize(term: str) -> str:
    value = " ".join(term.split())
    if not 2 <= len(value) <= MAX_TERM or any(ord(char) < 32 for char in value):
        raise ValueError("Search needs 2–160 characters")
    return value


@dataclass(frozen=True)
class Matches:
    items: list[DictRow] = field(repr=False)
    notes: list[DictRow] = field(repr=False)
    messages: list[DictRow] = field(repr=False)
    scan_limited: bool = False


class SearchStore:
    def __init__(self, database_url: str, protector: FieldProtector) -> None:
        self._database_url = database_url
        self._protector = protector

    def find(self, term: str, conversation: UUID | None = None) -> Matches:
        term = normalize(term)
        with psycopg.connect(
            self._database_url,
            row_factory=dict_row,
            connect_timeout=3,
            options="-c statement_timeout=5000",
        ) as connection:
            if conversation is None:
                connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            else:
                scope = connection.execute(
                    "SELECT 1 FROM ingest.conversations WHERE id = %s AND enabled FOR SHARE",
                    (conversation,),
                ).fetchone()
                if scope is None:
                    raise SearchUnavailable
            params = {"term": term, "scope": conversation, "limit": MAX_RESULTS}
            items = connection.execute(
                """
                SELECT i.ref, i.summary, i.kind, c.id AS conversation_id, c.title
                  FROM crm.items i JOIN ingest.conversations c ON c.id = i.conversation_id
                 WHERE c.enabled AND NOT i.source_redacted
                   AND (%(scope)s::uuid IS NULL OR c.id = %(scope)s)
                   AND to_tsvector('simple', i.summary) @@ plainto_tsquery('simple', %(term)s)
                   AND NOT EXISTS (
                       SELECT 1 FROM crm.item_source_privacy link
                       LEFT JOIN ingest.messages source ON source.id = link.message_id
                        AND source.conversation_id = c.id
                       WHERE link.item_id = i.id
                        AND (source.id IS NULL OR source.erased_reason = 'remote')
                   )
                 ORDER BY i.updated_at DESC, i.ref LIMIT %(limit)s
                """,
                params,
            ).fetchall()
            notes = connection.execute(
                """
                SELECT n.id, n.subject, n.body, c.id AS conversation_id, c.title
                  FROM knowledge.notes n
                  LEFT JOIN ingest.conversations c ON c.id = n.conversation_id
                 WHERE NOT n.source_redacted AND (n.conversation_id IS NULL OR c.enabled)
                   AND (%(scope)s::uuid IS NULL OR c.id = %(scope)s)
                   AND to_tsvector('simple', n.subject || ' ' || n.body)
                      @@ plainto_tsquery('simple', %(term)s)
                   AND (n.origin <> 'candidate' OR (
                       c.knowledge_enabled AND NOT EXISTS (
                           SELECT 1 FROM knowledge.candidate_source_privacy link
                           LEFT JOIN ingest.messages source ON source.id = link.message_id
                            AND source.conversation_id = c.id
                           WHERE link.candidate_id = n.candidate_id
                            AND (source.id IS NULL OR source.erased_reason = 'remote')
                       )
                   ))
                 ORDER BY n.updated_at DESC, n.id LIMIT %(limit)s
                """,
                params,
            ).fetchall()
            messages, limited = (
                self._messages(connection, conversation, term)
                if conversation is not None
                else ([], False)
            )
        return Matches(items, notes, messages, limited)

    def _messages(
        self, connection: psycopg.Connection[DictRow], conversation: UUID, term: str
    ) -> tuple[list[DictRow], bool]:
        found: list[DictRow] = []
        pattern = term.casefold()
        expires = monotonic() + MAX_MESSAGE_SCAN_SECONDS
        with connection.cursor(name="relance_private_message_search") as cursor:
            cursor.itersize = 64
            cursor.execute(
                """
                SELECT message.id, message.sent_at, message.body_enc, message.key_version
                  FROM ingest.messages message
                 WHERE message.conversation_id = %s AND message.body_enc IS NOT NULL
                 ORDER BY message.sent_ts_ms DESC, message.id DESC LIMIT %s
                """,
                (conversation, MAX_MESSAGE_SCAN + 1),
            )
            for count, row in enumerate(cursor, start=1):
                if count > MAX_MESSAGE_SCAN or monotonic() > expires or len(found) == MAX_RESULTS:
                    return found, True
                body = self._protector.reveal(
                    "message", row["id"], row["body_enc"], key_version=row["key_version"]
                )
                readable = " ".join(body.split())
                offset = readable.casefold().find(pattern)
                if offset >= 0:
                    start = max(0, offset - 80)
                    found.append(
                        {
                            "id": row["id"],
                            "sent_at": row["sent_at"],
                            "excerpt": readable[start : start + 400],
                        }
                    )
        return found, False
