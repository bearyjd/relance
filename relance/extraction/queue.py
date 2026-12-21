"""Advance a durable ingest cursor with body-free jobs and source revocations."""

import asyncio
from dataclasses import dataclass
from uuid import UUID

import psycopg

from .reader import IngestReader
from .redactions import RETRACTIONS, DerivedRedactions, SourceEvent

WORK = frozenset({"message.created", "message.edited", "message.quote_erased"})
MAX_PAGE = 1000


@dataclass(frozen=True)
class IngestEvent:
    seq: int
    type: str
    conversation_id: UUID | None
    message_id: UUID | None


class ExtractionQueue:
    def __init__(self, url: str) -> None:
        self._url = url
        self._redactions = DerivedRedactions(url)

    def cursor(self) -> int:
        with psycopg.connect(
            self._url, connect_timeout=3, options="-c statement_timeout=5000"
        ) as connection:
            row = connection.execute(
                "SELECT seq FROM core.extraction_cursor WHERE singleton"
            ).fetchone()
            if row is None:
                raise RuntimeError("Extraction cursor is not initialized")
            return int(row[0])

    def consume(self, after: int, page: list[IngestEvent]) -> bool:
        """Commit a page only if it still follows the durable ingest cursor."""
        if type(after) is not int or not 0 <= after < 2**63 or len(page) > MAX_PAGE:
            raise ValueError("Invalid ingest event page")
        seq = after
        for event in page:
            if type(event.seq) is not int or event.seq <= seq or event.seq >= 2**63:
                raise ValueError("Ingest event sequence must advance")
            seq = event.seq
        with psycopg.connect(
            self._url, connect_timeout=3, options="-c statement_timeout=5000"
        ) as connection:
            row = connection.execute(
                "SELECT seq FROM core.extraction_cursor WHERE singleton FOR UPDATE"
            ).fetchone()
            if row is None:
                raise RuntimeError("Extraction cursor is not initialized")
            if row[0] != after:
                return False
            for event in page:
                self._record(connection, event)
            if page:
                connection.execute(
                    "UPDATE core.extraction_cursor SET seq = %s WHERE singleton", (seq,)
                )
            return True

    def _record(
        self, connection: psycopg.Connection[tuple[object, ...]], event: IngestEvent
    ) -> None:
        if event.type not in WORK and event.type not in RETRACTIONS:
            return
        conversation = event.conversation_id
        message = event.message_id
        if conversation is None or message is None:
            raise ValueError("Relevant ingest events require conversation and message IDs")
        if event.type in RETRACTIONS:
            self._redactions.apply(
                SourceEvent(event.type, conversation, message), connection=connection
            )
        if event.type == "message.erased":
            connection.execute(
                "INSERT INTO core.extraction_erased (conversation_id, message_id, event_seq) "
                "VALUES (%s, %s, %s) ON CONFLICT (conversation_id, message_id) DO NOTHING",
                (conversation, message, event.seq),
            )
            connection.execute(
                "DELETE FROM core.extraction_pending "
                "WHERE conversation_id = %s AND message_id = %s",
                (conversation, message),
            )
            return
        revoked = connection.execute(
            "SELECT 1 FROM core.extraction_erased WHERE conversation_id = %s AND message_id = %s",
            (conversation, message),
        ).fetchone()
        if revoked is not None:
            return
        cursor = connection.execute(
            "INSERT INTO core.extraction_pending (message_id, conversation_id, event_seq) "
            "VALUES (%s, %s, %s) ON CONFLICT (message_id) DO UPDATE "
            "SET event_seq = EXCLUDED.event_seq, ready_at = now(), attempts = 0 "
            "WHERE core.extraction_pending.conversation_id = EXCLUDED.conversation_id",
            (message, conversation, event.seq),
        )
        if cursor.rowcount != 1:
            raise ValueError("An ingest message changed conversation scope")


async def collect_events(queue: ExtractionQueue, ingest: IngestReader, *, limit: int = 100) -> int:
    """Collect one trusted page. A concurrent collector can safely commit it first."""
    after = await asyncio.to_thread(queue.cursor)
    rows = await ingest.events(after, limit)
    if not rows:
        return 0
    page = [IngestEvent(row.seq, row.type, row.conversation_id, row.message_id) for row in rows]
    return len(page) if await asyncio.to_thread(queue.consume, after, page) else 0
