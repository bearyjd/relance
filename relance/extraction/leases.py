"""Claim body-free extraction jobs and persist retries, releases or acknowledgements."""

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import psycopg
from psycopg.rows import DictRow, dict_row

from relance.db.limits import LIMITS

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


@dataclass(frozen=True)
class Early:
    """Work past the short wait only. It may run now if it is from a VIP or its text is urgent."""

    messages: frozenset[UUID]
    vip: bool


class LostLease(RuntimeError):
    """The leased work was changed, reclaimed, expired or lost its conversation consent."""


class Leases:
    def __init__(self, url: str) -> None:
        self._url = url

    def _connect(self) -> Connection:
        connection = psycopg.connect(self._url, row_factory=dict_row, **LIMITS)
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
        # In UTC, because Python adds seconds to the wall clock of the session's zone.
        return row["stamp"].astimezone(UTC)

    @staticmethod
    def _permission(connection: Connection, conversation: UUID) -> str | None:
        row = connection.execute(
            "SELECT xmin::text AS version FROM ingest.conversations "
            "WHERE id = %s AND enabled FOR SHARE",
            (conversation,),
        ).fetchone()
        return str(row["version"]) if row is not None else None

    @staticmethod
    def _takes_notes(connection: Connection, conversation: UUID) -> bool:
        row = connection.execute(
            "SELECT 1 FROM ingest.conversations WHERE id = %s AND knowledge_enabled",
            (conversation,),
        ).fetchone()
        return row is not None

    def ready(self) -> list[UUID]:
        """List conversations with work past its retry delay, the longest waiting first."""
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT conversation_id FROM core.extraction_pending "
                "WHERE ready_at <= clock_timestamp() "
                "GROUP BY conversation_id ORDER BY min(event_seq)"
            ).fetchall()
        return [row["conversation_id"] for row in rows]

    def early(
        self, conversation: UUID, *, crm: bool = True, knowledge: bool = True
    ) -> Early | None:
        """Find work that a priority claim would lease, with the VIP marks as they are now."""
        with self._connect() as connection:
            now = self._locked_time(connection)
            if self._usable(connection, conversation, crm=crm, knowledge=knowledge) is None:
                return None
            rows = self._idle(connection, conversation, now, priority=True)
            if not rows:
                return None
            messages = [row["message_id"] for row in rows]
            row = connection.execute(
                "SELECT crm.vip_waiting(%s, %s::uuid[]) AS vip", (conversation, messages)
            ).fetchone()
        return Early(frozenset(messages), row is not None and row["vip"] is True)

    def _usable(
        self, connection: Connection, conversation: UUID, *, crm: bool, knowledge: bool
    ) -> str | None:
        """Return the consent version if an active consumer would use this conversation."""
        permission = self._permission(connection, conversation)
        if permission is None or not (
            crm or (knowledge and self._takes_notes(connection, conversation))
        ):
            return None
        return permission

    @staticmethod
    def _idle(
        connection: Connection, conversation: UUID, now: datetime, *, priority: bool
    ) -> list[DictRow]:
        """Read the next batch of messages, or nothing if the conversation must wait longer."""
        rows = connection.execute(
            "SELECT message_id, event_seq, last_activity_at FROM core.extraction_pending "
            "WHERE conversation_id = %s AND ready_at <= %s AND last_activity_at IS NOT NULL "
            "ORDER BY event_seq LIMIT %s",
            (conversation, now, MAX_BATCH),
        ).fetchall()
        if rows and now < eligible_at(
            count=len(rows),
            last_event=max(row["last_activity_at"] for row in rows),
            priority=priority,
        ):
            return []
        return rows

    def claim(
        self,
        conversation: UUID,
        *,
        priority: bool = False,
        crm: bool = True,
        knowledge: bool = True,
    ) -> Lease | None:
        """Lease ready work, unless no active consumer would use what this conversation holds."""
        with self._connect() as connection:
            now = self._locked_time(connection)
            permission = self._usable(connection, conversation, crm=crm, knowledge=knowledge)
            if permission is None:
                return None
            active = connection.execute(
                "SELECT 1 FROM core.extraction_pending WHERE conversation_id = %s "
                "AND lease_id IS NOT NULL AND lease_scope_xid = %s AND lease_until > %s LIMIT 1",
                (conversation, permission, now),
            ).fetchone()
            if active is not None:
                return None
            ordinary = self._idle(connection, conversation, now, priority=priority)
            quotes = connection.execute(
                "SELECT message_id, event_seq FROM core.extraction_pending "
                "WHERE conversation_id = %s AND ready_at <= %s AND last_activity_at IS NULL "
                "ORDER BY event_seq LIMIT %s",
                (conversation, now, MAX_BATCH),
            ).fetchall()
            rows = sorted((quotes + ordinary)[:MAX_BATCH], key=lambda row: row["event_seq"])
            if not rows:
                return None
            lease_id = uuid4()
            deadline = now + timedelta(seconds=LEASE_SECONDS)
            jobs = tuple(Work(row["message_id"], row["event_seq"]) for row in rows)
            connection.execute(
                "UPDATE core.extraction_pending SET lease_id = %s, lease_until = %s, "
                "lease_scope_xid = %s "
                "WHERE conversation_id = %s AND message_id = ANY(%s)",
                (lease_id, deadline, permission, conversation, [work.message_id for work in jobs]),
            )
            return Lease(lease_id, conversation, jobs, deadline)

    def narrow(self, lease: Lease, count: int) -> Lease:
        """Keep the first jobs of a lease and return the others, which stay ready to claim."""
        if not 0 < count < len(lease.jobs):
            raise ValueError("A narrowed lease keeps some of its jobs and returns the others")
        kept = replace(lease, jobs=lease.jobs[:count])
        with self._connect() as connection:
            self._locked_time(connection)
            connection.execute(
                "UPDATE core.extraction_pending SET lease_id = NULL, lease_until = NULL, "
                "lease_scope_xid = NULL "
                "WHERE lease_id = %s AND conversation_id = %s AND NOT message_id = ANY(%s)",
                (lease.id, lease.conversation, [job.message_id for job in kept.jobs]),
            )
        return kept

    def release(self, lease: Lease) -> bool:
        """Release a lease without acknowledging or removing any extraction work."""
        with self._connect() as connection:
            self._locked_time(connection)
            return self._release(connection, lease)

    def defer(self, lease: Lease) -> bool:
        """Persist a capped retry delay after a transient provider error."""
        with self._connect() as connection:
            now = self._locked_time(connection)
            permission = self._permission(connection, lease.conversation)
            rows = self._current_rows(connection, lease, permission) if permission else []
            if not rows:
                self._release(connection, lease)
                return False
            attempts = [min(row["attempts"] + 1, 2**31 - 1) for row in rows]
            ready = [retry_at(now=now, failures=count) for count in attempts]
            connection.execute(
                """
                UPDATE core.extraction_pending job
                   SET attempts = retries.attempts, ready_at = retries.ready_at,
                       lease_id = NULL, lease_until = NULL, lease_scope_xid = NULL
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

    @contextmanager
    def settle(self, lease: Lease) -> Iterator[tuple[Connection, DictRow]]:
        """Write derivatives and acknowledge their leased work in one transaction.

        The cursor lock orders this against the redaction consumer and other writers. The
        conversation lock orders it against ingest mutations and consent changes. Leaving the
        block removes the leased jobs. An exception rolls back everything and keeps them.
        """
        with self._connect() as connection:
            self._locked_time(connection)
            scope = connection.execute(
                "SELECT xmin::text AS version, channel, knowledge_enabled, knowledge_generation "
                "FROM ingest.conversations WHERE id = %s AND enabled FOR UPDATE",
                (lease.conversation,),
            ).fetchone()
            if scope is None or not self._current_rows(connection, lease, str(scope["version"])):
                raise LostLease("The extraction lease is no longer current")
            yield connection, scope
            finished = connection.execute(
                "DELETE FROM core.extraction_pending WHERE lease_id = %s AND conversation_id = %s",
                (lease.id, lease.conversation),
            )
            if finished.rowcount != len(lease.jobs):
                raise LostLease("The leased work changed before its acknowledgement")

    @staticmethod
    def _current_rows(connection: Connection, lease: Lease, permission: str) -> list[DictRow]:
        rows = connection.execute(
            "SELECT message_id, event_seq, attempts FROM core.extraction_pending "
            "WHERE lease_id = %s AND conversation_id = %s AND lease_scope_xid = %s "
            "AND lease_until > clock_timestamp() ORDER BY event_seq LIMIT %s",
            (lease.id, lease.conversation, permission, MAX_BATCH + 1),
        ).fetchall()
        actual = tuple(Work(row["message_id"], row["event_seq"]) for row in rows)
        return rows if len(actual) <= MAX_BATCH and actual == lease.jobs else []

    @staticmethod
    def _release(connection: Connection, lease: Lease) -> bool:
        released = connection.execute(
            "UPDATE core.extraction_pending SET lease_id = NULL, lease_until = NULL, "
            "lease_scope_xid = NULL "
            "WHERE lease_id = %s AND conversation_id = %s",
            (lease.id, lease.conversation),
        )
        return released.rowcount > 0
