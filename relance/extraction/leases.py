"""Claim body-free extraction jobs and persist retries or releases."""

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from uuid import UUID, uuid4

import psycopg
from psycopg.rows import DictRow, dict_row

from .schedule import MAX_BATCH, eligible_at, retry_at

LEASE_SECONDS = 360
Connection = psycopg.Connection[DictRow]


@dataclass(frozen=True)
class Work:
    message_id: UUID
    event_seq: int


@dataclass(frozen=True)
class Lease:
    id: UUID
    conversation: UUID
    jobs: tuple[Work, ...] = field(repr=False)
    expires_at: datetime


class Leases:
    def __init__(self, url: str) -> None:
        self._url = url

    def _connect(self) -> Connection:
        connection = psycopg.connect(
            self._url, row_factory=dict_row, connect_timeout=3, options="-c statement_timeout=5000"
        )
        connection.isolation_level = psycopg.IsolationLevel.READ_COMMITTED
        return connection

    @staticmethod
    def _locked_time(connection: Connection) -> datetime:
        cursor = connection.execute(
            "SELECT seq FROM core.extraction_cursor WHERE singleton FOR UPDATE"
        ).fetchone()
        if cursor is None:
            raise RuntimeError("Extraction cursor is not initialized")
        row = connection.execute("SELECT clock_timestamp() AS stamp").fetchone()
        if row is None or not isinstance(row["stamp"], datetime):
            raise RuntimeError("Could not read the extraction queue clock")
        return row["stamp"]

    @staticmethod
    def _enabled(connection: Connection, conversation: UUID) -> bool:
        return (
            connection.execute(
                "SELECT 1 FROM ingest.conversations WHERE id = %s AND enabled FOR SHARE",
                (conversation,),
            ).fetchone()
            is not None
        )

    def claim(self, conversation: UUID, *, priority: bool = False) -> Lease | None:
        with self._connect() as connection:
            now = self._locked_time(connection)
            if not self._enabled(connection, conversation):
                return None
            active = connection.execute(
                "SELECT 1 FROM core.extraction_pending WHERE conversation_id = %s "
                "AND lease_until > %s LIMIT 1",
                (conversation, now),
            ).fetchone()
            if active is not None:
                return None
            rows = connection.execute(
                "SELECT message_id, event_seq, last_activity_at FROM core.extraction_pending "
                "WHERE conversation_id = %s AND ready_at <= %s ORDER BY event_seq LIMIT %s",
                (conversation, now, MAX_BATCH),
            ).fetchall()
            if not rows:
                return None
            activity = [
                row["last_activity_at"] for row in rows if row["last_activity_at"] is not None
            ]
            if activity and now < eligible_at(
                count=len(activity), last_event=max(activity), priority=priority
            ):
                rows = [row for row in rows if row["last_activity_at"] is None]
                if not rows:
                    return None
            lease_id = uuid4()
            deadline = now + timedelta(seconds=LEASE_SECONDS)
            jobs = tuple(Work(row["message_id"], row["event_seq"]) for row in rows)
            connection.execute(
                "UPDATE core.extraction_pending SET lease_id = %s, lease_until = %s "
                "WHERE conversation_id = %s AND message_id = ANY(%s)",
                (lease_id, deadline, conversation, [work.message_id for work in jobs]),
            )
            return Lease(lease_id, conversation, jobs, deadline)

    def release(self, lease: Lease) -> bool:
        """Release a lease without acknowledging or removing any extraction work."""
        with self._connect() as connection:
            self._locked_time(connection)
            return self._release(connection, lease)

    def defer(self, lease: Lease) -> bool:
        """Persist a capped retry delay after a transient provider error."""
        with self._connect() as connection:
            now = self._locked_time(connection)
            rows = self._current_rows(connection, lease)
            if not rows:
                self._release(connection, lease)
                return False
            attempts = [min(row["attempts"] + 1, 2**31 - 1) for row in rows]
            ready = [retry_at(now=now, failures=count) for count in attempts]
            connection.execute(
                """
                UPDATE core.extraction_pending job
                   SET attempts = retries.attempts, ready_at = retries.ready_at,
                       lease_id = NULL, lease_until = NULL
                  FROM unnest(%s::uuid[], %s::integer[], %s::timestamptz[])
                       AS retries(message_id, attempts, ready_at)
                 WHERE job.lease_id = %s AND job.conversation_id = %s
                   AND job.message_id = retries.message_id
                """,
                (
                    [row["message_id"] for row in rows],
                    attempts,
                    ready,
                    lease.id,
                    lease.conversation,
                ),
            )
            return True

    @staticmethod
    def _current_rows(connection: Connection, lease: Lease) -> list[DictRow]:
        rows = connection.execute(
            "SELECT message_id, event_seq, attempts FROM core.extraction_pending "
            "WHERE lease_id = %s AND conversation_id = %s AND lease_until > clock_timestamp() "
            "ORDER BY event_seq",
            (lease.id, lease.conversation),
        ).fetchall()
        actual = tuple(Work(row["message_id"], row["event_seq"]) for row in rows)
        return rows if actual == lease.jobs else []

    @staticmethod
    def _release(connection: Connection, lease: Lease) -> bool:
        released = connection.execute(
            "UPDATE core.extraction_pending SET lease_id = NULL, lease_until = NULL "
            "WHERE lease_id = %s AND conversation_id = %s",
            (lease.id, lease.conversation),
        )
        return released.rowcount > 0
