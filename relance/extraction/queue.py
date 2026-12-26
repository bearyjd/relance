"""Advance a durable ingest cursor with body-free jobs and source redactions."""

import asyncio
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

import psycopg

from relance.crm.corrections import erase_corrections, prune_stale_corrections
from relance.crm.rules import flag_done_reactions, raise_voice_note
from relance.db.limits import LIMITS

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
    created_at: datetime


@dataclass(frozen=True)
class Backlog:
    """One conversation's waiting work, counted without reading what it is."""

    conversation_id: UUID
    messages: int
    failed: int  # Messages a provider attempt has failed for; they wait for a retry.


class ExtractionQueue:
    def __init__(self, url: str, *, crm: bool = False) -> None:
        """With `crm`, collecting an event also applies the item rules that need no model."""
        self._url = url
        self._crm = crm
        self._redactions = DerivedRedactions(url)

    def cursor(self) -> int:
        with psycopg.connect(self._url, **LIMITS) as connection:
            row = connection.execute(
                "SELECT seq FROM core.extraction_cursor WHERE singleton"
            ).fetchone()
            if row is None:
                raise RuntimeError("Extraction cursor is not initialized")
            return int(row[0])

    def position(self) -> tuple[int, int]:
        """The cursor with the number of purge steps so far. A page is only valid for both."""
        with psycopg.connect(self._url, **LIMITS) as connection:
            row = connection.execute(
                "SELECT seq, purges FROM core.extraction_cursor WHERE singleton"
            ).fetchone()
            if row is None:
                raise RuntimeError("Extraction cursor is not initialized")
            return int(row[0]), int(row[1])

    def advance_purge(self, *, limit: int = 100) -> bool:
        """Commit one step of the first purge that is due. True means another step is ready.

        A purge whose step the database refused is postponed, so that the next call can go on
        with another one.
        """
        try:
            with psycopg.connect(self._url, **LIMITS) as connection:
                # Below the 5 s after which Signal ingest gives up on a conversation locked here.
                connection.execute("SET LOCAL statement_timeout = '4s'")
                row = connection.execute("SELECT core.advance_purge(%s)", (limit,)).fetchone()
        except psycopg.Error as error:
            if error.sqlstate is not None:  # otherwise the database was not reached
                with suppress(psycopg.Error), psycopg.connect(self._url, **LIMITS) as connection:
                    connection.execute("SELECT core.postpone_purge()")
            raise
        if row is None:
            raise RuntimeError("The purge step returned no result")
        return bool(row[0])

    def pending(self) -> int:
        """Count the messages waiting for extraction, without reading what they are."""
        with psycopg.connect(self._url, **LIMITS) as connection:
            row = connection.execute("SELECT count(*) FROM core.extraction_pending").fetchone()
            if row is None:
                raise RuntimeError("Could not count pending extraction work")
            return int(row[0])

    def backlog(self) -> list[Backlog]:
        with psycopg.connect(self._url, **LIMITS) as connection:
            rows = connection.execute(
                "SELECT conversation_id, count(*), count(*) FILTER (WHERE attempts > 0) "
                "FROM core.extraction_pending GROUP BY conversation_id"
            ).fetchall()
        return [Backlog(row[0], row[1], row[2]) for row in rows]

    def consume(self, after: int, page: list[IngestEvent], *, purges: int | None = None) -> bool:
        """Commit a page only if it still follows the durable ingest cursor.

        With `purges`, a page read before a later purge step is refused too. It could name a
        message that is gone by now.
        """
        if type(after) is not int or not 0 <= after < 2**63 or len(page) > MAX_PAGE:
            raise ValueError("Invalid ingest event page")
        seq = after
        for event in page:
            if type(event.seq) is not int or event.seq <= seq or event.seq >= 2**63:
                raise ValueError("Ingest event sequence must advance")
            seq = event.seq
        with psycopg.connect(self._url, **LIMITS) as connection:
            row = connection.execute(
                "SELECT seq, purges FROM core.extraction_cursor WHERE singleton FOR UPDATE"
            ).fetchone()
            if row is None:
                raise RuntimeError("Extraction cursor is not initialized")
            if row[0] != after or purges not in (None, row[1]):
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
        cleanup_only = event.type == "message.correction_invalidated"
        expired = event.type == "message.expired"
        reacted = event.type == "message.reacted" and self._crm
        relevant = event.type in WORK or event.type in RETRACTIONS or expired or reacted
        if not cleanup_only and not relevant:
            return
        conversation = event.conversation_id
        message = event.message_id
        if conversation is None or message is None or event.created_at.utcoffset() is None:
            raise ValueError(
                "Relevant ingest events require conversation and message IDs and a timestamp"
            )
        if cleanup_only:
            prune_stale_corrections(connection, conversation, message)
            return
        if reacted:
            flag_done_reactions(connection, conversation, [message])
            return
        if event.type == "message.created" and self._crm:
            raise_voice_note(connection, message)
        current = connection.execute(
            "SELECT conversation_id, lease_id FROM core.extraction_pending WHERE message_id = %s",
            (message,),
        ).fetchone()
        if current is not None:
            if current[0] != conversation:
                raise ValueError("An ingest message changed conversation scope")
            if current[1] is not None:
                connection.execute(
                    "UPDATE core.extraction_pending SET lease_id = NULL, lease_until = NULL, "
                    "lease_scope_xid = NULL "
                    "WHERE conversation_id = %s AND lease_id = %s",
                    (conversation, current[1]),
                )
        if expired:
            # An example goes with the text it quotes. Items and notes stay.
            erase_corrections(connection, conversation, message)
        if event.type == "message.edited":
            prune_stale_corrections(connection, conversation, message)
        if event.type in RETRACTIONS:
            self._redactions.apply(
                SourceEvent(event.type, conversation, message), connection=connection
            )
        if expired or event.type == "message.erased":
            connection.execute(
                "DELETE FROM core.extraction_pending "
                "WHERE conversation_id = %s AND message_id = %s",
                (conversation, message),
            )
            return
        reset_retry = event.type != "message.quote_erased"
        activity_at = event.created_at if reset_retry else None
        connection.execute(
            """
            INSERT INTO core.extraction_pending
              (message_id, conversation_id, event_seq, last_activity_at)
            SELECT %s, %s, %s, %s
             -- Losing its quote brings back no text for a message that has expired.
             WHERE NOT EXISTS (
                 SELECT 1 FROM ingest.messages WHERE id = %s AND body_enc IS NULL
             )
            ON CONFLICT (message_id) DO UPDATE SET
              event_seq = EXCLUDED.event_seq, lease_id = NULL, lease_until = NULL,
              lease_scope_xid = NULL,
              last_activity_at = GREATEST(
                  core.extraction_pending.last_activity_at, EXCLUDED.last_activity_at
              ),
              ready_at = CASE WHEN %s THEN now() ELSE core.extraction_pending.ready_at END,
              attempts = CASE WHEN %s THEN 0 ELSE core.extraction_pending.attempts END
            """,
            (message, conversation, event.seq, activity_at, message, reset_retry, reset_retry),
        )


async def collect_events(queue: ExtractionQueue, ingest: IngestReader, *, limit: int = 100) -> int:
    """Collect one trusted page. A concurrent collector can safely commit it first."""
    after, purges = await asyncio.to_thread(queue.position)
    rows = await ingest.events(after, limit)
    if not rows:
        return 0
    page = [
        IngestEvent(row.seq, row.type, row.conversation_id, row.message_id, row.created_at)
        for row in rows
    ]
    committed = await asyncio.to_thread(queue.consume, after, page, purges=purges)
    return len(page) if committed else 0
