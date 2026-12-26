"""Owner search over derived text and one enabled conversation's encrypted messages."""

from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass, field
from ipaddress import ip_address
from subprocess import DEVNULL, PIPE, TimeoutExpired, run
from threading import BoundedSemaphore
from time import monotonic
from typing import TypeVar
from uuid import UUID

import psycopg
from psycopg.abc import PQGen
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.rows import DictRow, dict_row

from relance.db.fields import FieldProtector

MAX_TERM = 160
MAX_RESULTS = 50
MAX_MESSAGE_SCAN = 20_000
MESSAGE_BATCH = 64
MAX_SEARCH_BODY_BYTES = 262_144
MAX_CONCURRENT_SEARCHES = 2
SEARCH_SECONDS = 4
Connection = psycopg.Connection[DictRow]
T = TypeVar("T")


class SearchUnavailable(LookupError):
    """The requested conversation is absent or disabled."""


class SearchTimedOut(RuntimeError):
    """The search cannot safely return results within its time budget."""


class _SearchConnection(psycopg.Connection[DictRow]):
    deadline: float

    def wait[R](self, gen: PQGen[R], interval: float = 0.1, timeout: float | None = None) -> R:
        remaining = self.deadline - monotonic()
        if remaining <= 0:
            gen.close()
            self.close()
            raise SearchTimedOut
        try:
            return super().wait(
                gen,
                interval=interval,
                timeout=remaining if timeout is None else min(remaining, timeout),
            )
        except psycopg.OperationalError:
            gen.close()
            self.close()
            raise SearchTimedOut from None


def _numeric_dsn(database_url: str, deadline: float) -> str:
    parameters = conninfo_to_dict(database_url)
    host = str(parameters.get("host", ""))
    if not host or host.startswith(("/", "@")):
        return database_url
    if "," in host or "," in str(parameters.get("hostaddr", "")):
        raise SearchTimedOut
    if parameters.get("hostaddr"):
        return database_url
    try:
        address = str(ip_address(host))
    except ValueError:
        try:
            result = run(  # noqa: S603 - fixed executable, separate hostname argument
                ["/usr/bin/getent", "ahosts", "--", host],
                stdin=DEVNULL,
                stdout=PIPE,
                stderr=DEVNULL,
                timeout=min(1.0, deadline - monotonic()),
                check=False,
            )
            if result.returncode != 0 or not result.stdout:
                raise SearchTimedOut
            address = str(ip_address(result.stdout.split()[0].decode("ascii")))
        except (TimeoutExpired, OSError, ValueError):
            raise SearchTimedOut from None
    return make_conninfo(database_url, hostaddr=address)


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
    candidates: list[DictRow] = field(default_factory=list, repr=False)


class SearchStore:
    def __init__(self, database_url: str, protector: FieldProtector) -> None:
        self._database_url = database_url
        self._protector = protector
        self._slots = BoundedSemaphore(MAX_CONCURRENT_SEARCHES)

    def render(
        self,
        term: str,
        conversation: UUID | None,
        draw: Callable[[Matches, list[DictRow]], T],
    ) -> T:
        term = normalize(term)
        if not self._slots.acquire(blocking=False):
            raise SearchTimedOut
        deadline = monotonic() + SEARCH_SECONDS
        try:
            with closing(
                _SearchConnection.connect(
                    _numeric_dsn(self._database_url, deadline),
                    row_factory=dict_row,
                    connect_timeout=3,
                    options="-c statement_timeout=4000 -c idle_in_transaction_session_timeout=6000",
                )
            ) as connection:
                connection.deadline = deadline
                connection.isolation_level = psycopg.IsolationLevel.READ_COMMITTED
                results, choices = self._find(connection, term, conversation, deadline)
                _remaining_for_cpu(deadline)
                rendered = draw(results, choices)
                _remaining_for_cpu(deadline)
                return rendered
        except (psycopg.errors.QueryCanceled, psycopg.OperationalError):
            raise SearchTimedOut from None
        finally:
            self._slots.release()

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
        candidates = self._candidates(connection, term, conversation, deadline)
        scanned, limited = (
            self._message_ids(connection, conversation, term, deadline)
            if conversation is not None
            else ([], False)
        )
        scopes = sorted(
            {
                row["conversation_id"]
                for row in [*items, *notes, *candidates]
                if row["conversation_id"] is not None
            }
            | ({conversation} if conversation is not None else set())
        )
        _remaining(connection, deadline)
        visible = connection.execute(
            "SELECT id, title, channel FROM ingest.conversations WHERE id = ANY(%s) AND enabled "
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
        candidates = self._candidates(
            connection,
            term,
            conversation,
            deadline,
            ids=[row["id"] for row in candidates],
            visible=[row["id"] for row in visible],
        )
        messages, final_limited = (
            self._message_results(connection, conversation, scanned, term, deadline)
            if conversation is not None and scanned
            else ([], False)
        )
        choices = [row for row in visible if row["id"] == conversation]
        limited = limited or final_limited
        return Matches(items, notes, messages, limited, candidates), choices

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
            SELECT i.id, i.ref, i.kind, i.channel, c.id AS conversation_id, c.title,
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
            SELECT n.id, c.id AS conversation_id, c.title, c.channel,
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
                   c.knowledge_enabled AND EXISTS (
                       SELECT 1 FROM knowledge.candidate_source_privacy link
                        WHERE link.candidate_id = n.candidate_id
                   ) AND NOT EXISTS (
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

    @staticmethod
    def _candidates(
        connection: Connection,
        term: str,
        conversation: UUID | None,
        deadline: float,
        *,
        ids: list[UUID] | None = None,
        visible: list[UUID] | None = None,
    ) -> list[DictRow]:
        """Pending candidates whose text the review page would show now.

        The source check covers erasure and edits. The review page hides such text, so matching
        on it would disclose it.
        """
        _remaining(connection, deadline)
        return connection.execute(
            """
            SELECT k.id, k.ref, c.id AS conversation_id, c.title, c.channel,
                   (extract(epoch FROM k.created_at) * 1000000)::bigint AS created_us,
                   CASE WHEN %(ids)s::uuid[] IS NOT NULL THEN k.subject END AS subject,
                   CASE WHEN %(ids)s::uuid[] IS NOT NULL THEN k.body END AS body
              FROM knowledge.candidates k JOIN ingest.conversations c ON c.id = k.conversation_id
             WHERE c.enabled AND c.knowledge_enabled AND NOT k.source_redacted
               AND k.status = 'pending'
               AND k.updated_at > clock_timestamp() - interval '720 hours'
               AND (%(scope)s::uuid IS NULL OR c.id = %(scope)s)
               AND (%(ids)s::uuid[] IS NULL OR k.id = ANY(%(ids)s))
               AND (%(visible)s::uuid[] IS NULL OR c.id = ANY(%(visible)s))
               AND to_tsvector('simple', k.subject || ' ' || k.body)
                  @@ plainto_tsquery('simple', %(term)s)
               AND EXISTS (
                   SELECT 1 FROM knowledge.candidate_sources citation
                    WHERE citation.candidate_id = k.id
               )
               AND knowledge.candidate_source_problem(k.id, c.id) IS NULL
             ORDER BY k.updated_at DESC, k.ref LIMIT %(limit)s
            """,
            {
                "term": term,
                "scope": conversation,
                "limit": MAX_RESULTS,
                "ids": ids,
                "visible": visible,
            },
        ).fetchall()

    def _message_ids(
        self, connection: Connection, conversation: UUID, term: str, deadline: float
    ) -> tuple[list[UUID], bool]:
        found: list[UUID] = []
        scanned = 0
        limited = False
        _remaining(connection, deadline)
        with connection.cursor(name="relance_private_message_search") as cursor:
            cursor.execute(
                """
                SELECT id FROM ingest.messages
                 WHERE conversation_id = %s AND body_enc IS NOT NULL
                 ORDER BY sent_ts_ms DESC, id DESC LIMIT %s
                """,
                (conversation, MAX_MESSAGE_SCAN + 1),
            )
            while True:
                _remaining(connection, deadline)
                rows = cursor.fetchmany(MESSAGE_BATCH)
                if not rows:
                    return found, limited
                remaining = MAX_MESSAGE_SCAN - scanned
                ids = [row["id"] for row in rows[:remaining]]
                if ids:
                    matches, skipped = self._message_batch(
                        connection, conversation, ids, term, deadline
                    )
                    found.extend(matches)
                    limited = limited or skipped
                    scanned += len(ids)
                if len(ids) < len(rows) or len(found) >= MAX_RESULTS:
                    return found[:MAX_RESULTS], True

    def _message_batch(
        self,
        connection: Connection,
        conversation: UUID,
        ids: list[UUID],
        term: str,
        deadline: float,
    ) -> tuple[list[UUID], bool]:
        found: list[UUID] = []
        limited = False
        # The cursor carries only IDs. Each batch reads current consent and ciphertext
        # under the same conversation lock as ingest. Roll the read-only savepoint back
        # to release its lock before advancing the scan.
        with connection.transaction() as batch:
            _remaining(connection, deadline)
            visible = connection.execute(
                "SELECT id FROM ingest.conversations WHERE id = %s AND enabled FOR SHARE",
                (conversation,),
            ).fetchone()
            if visible is None:
                raise SearchUnavailable
            _remaining(connection, deadline)
            members = connection.execute(
                """
                SELECT id, key_version,
                       CASE WHEN octet_length(body_enc) <= %s THEN body_enc END AS body_enc
                  FROM ingest.messages
                 WHERE conversation_id = %s AND id = ANY(%s) AND body_enc IS NOT NULL
                 ORDER BY sent_ts_ms DESC, id DESC
                """,
                (MAX_SEARCH_BODY_BYTES, conversation, ids),
            ).fetchall()
            for row in members:
                _remaining_for_cpu(deadline)
                if row["body_enc"] is None:
                    limited = True
                elif _excerpt(self._body(row), term) is not None:
                    found.append(row["id"])
            raise psycopg.Rollback(batch)
        return found, limited

    def _message_results(
        self,
        connection: Connection,
        conversation: UUID,
        ids: list[UUID],
        term: str,
        deadline: float,
    ) -> tuple[list[DictRow], bool]:
        _remaining(connection, deadline)
        rows = connection.execute(
            """
            SELECT id, sent_at, key_version,
                   CASE WHEN octet_length(body_enc) <= %s THEN body_enc END AS body_enc
              FROM ingest.messages
             WHERE conversation_id = %s AND id = ANY(%s) AND body_enc IS NOT NULL
             ORDER BY sent_ts_ms DESC, id DESC
            """,
            (MAX_SEARCH_BODY_BYTES, conversation, ids),
        ).fetchall()
        hits = []
        limited = False
        for row in rows:
            _remaining_for_cpu(deadline)
            if row["body_enc"] is None:
                limited = True
                continue
            excerpt = _excerpt(self._body(row), term)
            if excerpt is not None:
                hits.append({"id": row["id"], "sent_at": row["sent_at"], "excerpt": excerpt})
        return hits, limited

    def _body(self, row: DictRow) -> str:
        return self._protector.reveal(
            "message", row["id"], row["body_enc"], key_version=row["key_version"]
        )


def _remaining_for_cpu(deadline: float) -> None:
    if monotonic() >= deadline:
        raise SearchTimedOut
