"""Owner search over derived text and one enabled conversation's encrypted messages."""

from collections.abc import Callable
from dataclasses import dataclass, field
from time import monotonic
from typing import TypeVar
from uuid import UUID

import psycopg
from psycopg.rows import DictRow, dict_row

from relance.db.fields import FieldProtector

MAX_TERM = 160
MAX_RESULTS = 50
MAX_MESSAGE_SCAN = 20_000
SEARCH_SECONDS = 4
Connection = psycopg.Connection[DictRow]
T = TypeVar("T")


class SearchUnavailable(LookupError):
    """The requested conversation is absent or disabled."""


class SearchTimedOut(RuntimeError):
    """The search cannot safely return results within its time budget."""


def normalize(term: str) -> str:
    value = " ".join(term.split())
    if not 2 <= len(value) <= MAX_TERM or any(ord(char) < 32 for char in value):
        raise ValueError("Search needs 2–160 characters")
    return value


def _remaining(connection: Connection, deadline: float) -> None:
    millis = int((deadline - monotonic()) * 1000)
    if millis <= 0:
        raise SearchTimedOut
    connection.execute("SELECT set_config('statement_timeout', %s, true)", (str(millis),))


def _excerpt(body: str, term: str) -> str | None:
    readable = " ".join(body.split())
    pattern = term.casefold()
    offset = readable.casefold().find(pattern)
    if offset < 0:
        return None
    width = first = end = 0
    for index, character in enumerate(readable):
        next_width = width + len(character.casefold())
        if width <= offset < next_width:
            first = index
        if next_width >= offset + len(pattern):
            end = index + 1
            break
        width = next_width
    start = max(0, end - 400, first - 80)
    if start > first:
        return "…" + readable[start + 1 : start + 400]
    return readable[start : start + 400]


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

    def render(
        self,
        term: str,
        conversation: UUID | None,
        draw: Callable[[Matches, list[DictRow]], T],
    ) -> T:
        term = normalize(term)
        deadline = monotonic() + SEARCH_SECONDS
        try:
            with psycopg.connect(
                self._database_url,
                row_factory=dict_row,
                connect_timeout=3,
                options="-c statement_timeout=4000",
            ) as connection:
                connection.isolation_level = psycopg.IsolationLevel.READ_COMMITTED
                results, choices = self._find(connection, term, conversation, deadline)
                _remaining_for_cpu(deadline)
                rendered = draw(results, choices)
                _remaining_for_cpu(deadline)
                return rendered
        except psycopg.errors.QueryCanceled:
            raise SearchTimedOut from None

    def _find(
        self, connection: Connection, term: str, conversation: UUID | None, deadline: float
    ) -> tuple[Matches, list[DictRow]]:
        if conversation is not None:
            _remaining(connection, deadline)
            scope = connection.execute(
                "SELECT 1 FROM ingest.conversations WHERE id = %s AND enabled",
                (conversation,),
            ).fetchone()
            if scope is None:
                raise SearchUnavailable
        items, notes = self._derived(connection, term, conversation, deadline)
        scanned, limited = (
            self._message_ids(connection, conversation, term, deadline)
            if conversation is not None
            else ([], False)
        )
        _remaining(connection, deadline)
        dropdown = connection.execute(
            "SELECT id FROM ingest.conversations WHERE enabled ORDER BY title, id LIMIT 100"
        ).fetchall()
        dropdown_ids = {row["id"] for row in dropdown}
        scopes = sorted(
            {
                row["conversation_id"]
                for row in [*items, *notes]
                if row["conversation_id"] is not None
            }
            | dropdown_ids
            | ({conversation} if conversation is not None else set())
        )
        _remaining(connection, deadline)
        visible = connection.execute(
            "SELECT id, title FROM ingest.conversations WHERE id = ANY(%s) AND enabled "
            "ORDER BY id FOR SHARE",
            (scopes,),
        ).fetchall()
        if conversation is not None and all(row["id"] != conversation for row in visible):
            raise SearchUnavailable
        # Only the final reads supply the response. The locks order them against ingest
        # edits, erasures and allowlist changes, including changes during the search scan.
        items, notes = self._derived(
            connection,
            term,
            conversation,
            deadline,
            item_ids=[row["id"] for row in items],
            note_ids=[row["id"] for row in notes],
            visible=[row["id"] for row in visible],
        )
        messages = (
            self._message_results(connection, conversation, scanned, term, deadline)
            if conversation is not None and scanned
            else []
        )
        choices = sorted(
            (row for row in visible if row["id"] in dropdown_ids or row["id"] == conversation),
            key=lambda row: (row["title"], row["id"]),
        )
        return Matches(items, notes, messages, limited), choices

    @staticmethod
    def _derived(
        connection: Connection,
        term: str,
        conversation: UUID | None,
        deadline: float,
        *,
        item_ids: list[UUID] | None = None,
        note_ids: list[UUID] | None = None,
        visible: list[UUID] | None = None,
    ) -> tuple[list[DictRow], list[DictRow]]:
        params = {
            "term": term,
            "scope": conversation,
            "limit": MAX_RESULTS,
            "items": item_ids,
            "notes": note_ids,
            "visible": visible,
        }
        _remaining(connection, deadline)
        items = connection.execute(
            """
            SELECT i.id, i.ref, i.kind, c.id AS conversation_id, c.title,
                   CASE WHEN %(items)s::uuid[] IS NOT NULL THEN i.summary END AS summary
              FROM crm.items i JOIN ingest.conversations c ON c.id = i.conversation_id
             WHERE c.enabled AND NOT i.source_redacted
               AND (%(scope)s::uuid IS NULL OR c.id = %(scope)s)
               AND (%(items)s::uuid[] IS NULL OR i.id = ANY(%(items)s))
               AND (%(visible)s::uuid[] IS NULL OR c.id = ANY(%(visible)s))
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
        _remaining(connection, deadline)
        notes = connection.execute(
            """
            SELECT n.id, c.id AS conversation_id, c.title,
                   CASE WHEN %(notes)s::uuid[] IS NOT NULL THEN n.subject END AS subject,
                   CASE WHEN %(notes)s::uuid[] IS NOT NULL THEN n.body END AS body
              FROM knowledge.notes n
              LEFT JOIN ingest.conversations c ON c.id = n.conversation_id
             WHERE NOT n.source_redacted AND (n.conversation_id IS NULL OR c.enabled)
               AND (%(scope)s::uuid IS NULL OR c.id = %(scope)s)
               AND (%(notes)s::uuid[] IS NULL OR n.id = ANY(%(notes)s))
               AND (%(visible)s::uuid[] IS NULL OR c.id IS NULL OR c.id = ANY(%(visible)s))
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
        return items, notes

    def _message_ids(
        self, connection: Connection, conversation: UUID, term: str, deadline: float
    ) -> tuple[list[UUID], bool]:
        found: list[UUID] = []
        scanned = 0
        _remaining(connection, deadline)
        with connection.cursor(name="relance_private_message_search") as cursor:
            cursor.execute(
                """
                SELECT message.id, message.body_enc, message.key_version
                  FROM ingest.messages message
                  JOIN ingest.conversations conversation
                    ON conversation.id = message.conversation_id
                 WHERE conversation.id = %s AND conversation.enabled
                   AND message.body_enc IS NOT NULL
                 ORDER BY message.sent_ts_ms DESC, message.id DESC LIMIT %s
                """,
                (conversation, MAX_MESSAGE_SCAN + 1),
            )
            while True:
                _remaining(connection, deadline)
                rows = cursor.fetchmany(64)
                if not rows:
                    return found, False
                for row in rows:
                    scanned += 1
                    if scanned > MAX_MESSAGE_SCAN or len(found) >= MAX_RESULTS:
                        return found, True
                    _remaining_for_cpu(deadline)
                    if _excerpt(self._body(row), term) is not None:
                        found.append(row["id"])

    def _message_results(
        self,
        connection: Connection,
        conversation: UUID,
        ids: list[UUID],
        term: str,
        deadline: float,
    ) -> list[DictRow]:
        _remaining(connection, deadline)
        rows = connection.execute(
            """
            SELECT id, sent_at, body_enc, key_version FROM ingest.messages
             WHERE conversation_id = %s AND id = ANY(%s) AND body_enc IS NOT NULL
             ORDER BY sent_ts_ms DESC, id DESC
            """,
            (conversation, ids),
        ).fetchall()
        hits = []
        for row in rows:
            _remaining_for_cpu(deadline)
            excerpt = _excerpt(self._body(row), term)
            if excerpt is not None:
                hits.append({"id": row["id"], "sent_at": row["sent_at"], "excerpt": excerpt})
        return hits

    def _body(self, row: DictRow) -> str:
        return self._protector.reveal(
            "message", row["id"], row["body_enc"], key_version=row["key_version"]
        )


def _remaining_for_cpu(deadline: float) -> None:
    if monotonic() >= deadline:
        raise SearchTimedOut
