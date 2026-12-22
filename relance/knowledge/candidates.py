"""Owner-controlled knowledge decisions and transactional vault delivery records."""

from contextlib import nullcontext
from dataclasses import dataclass
from datetime import timedelta
from enum import StrEnum
from typing import Literal
from uuid import UUID

import psycopg
from psycopg.rows import DictRow, dict_row

Status = Literal["pending", "approved", "rejected", "expired", "retracted"]
MAX_SUBJECT = 200
MAX_BODY = 4000


class Action(StrEnum):
    EDIT = "edit"
    APPROVE = "approve"
    REJECT = "reject"
    UNDO = "undo"


class InvalidDecision(ValueError):
    """The candidate action or text is invalid."""


class CandidateNotFound(LookupError):
    """No candidate matches the conversation and reference."""


@dataclass(frozen=True)
class CandidateText:
    subject: str
    body: str

    def normalized(self) -> "CandidateText":
        subject, body = self.subject.strip(), self.body.strip()
        if not subject or not body or len(subject) > MAX_SUBJECT or len(body) > MAX_BODY:
            raise InvalidDecision("Candidate text is empty or exceeds its size limit")
        if "\x00" in subject or "\x00" in body:
            raise InvalidDecision("Candidate text contains an unsupported character")
        return CandidateText(subject, body)


@dataclass(frozen=True)
class Decision:
    status: Status
    note: UUID | None = None


def target_status(status: Status, action: Action) -> Status:
    if not isinstance(action, Action):
        raise InvalidDecision("Unknown candidate action")
    if action == Action.UNDO and status == "rejected":
        return "pending"
    if status == "pending":
        if action == Action.APPROVE:
            return "approved"
        if action == Action.REJECT:
            return "rejected"
        if action == Action.EDIT:
            return "pending"
    raise InvalidDecision("Candidate action is unavailable in its current state")


class CandidateStore:
    def __init__(self, url: str) -> None:
        self._url = url

    def decide(
        self,
        conversation: UUID,
        ref: int,
        action: Action,
        *,
        expected_revision: int,
        text: CandidateText | None = None,
        transaction: psycopg.Connection[DictRow] | None = None,
    ) -> Decision:
        if type(expected_revision) is not int or expected_revision < 1:
            raise InvalidDecision("Invalid candidate revision")
        if (action == Action.EDIT) != (text is not None):
            raise InvalidDecision("Only editing requires candidate text")
        context = (
            nullcontext(transaction)
            if transaction is not None
            else psycopg.connect(
                self._url,
                row_factory=dict_row,
                connect_timeout=3,
                options="-c statement_timeout=5000",
            )
        )
        with context as connection, connection.transaction():
            isolation = connection.execute("SHOW transaction_isolation").fetchone()
            if isolation is None or isolation["transaction_isolation"] != "read committed":
                raise InvalidDecision("Candidate decisions require read committed isolation")
            # Every ingest mutation takes this conversation row FOR UPDATE before touching
            # messages. Keep the approval and source version check inside this lock, which
            # also serializes decisions so a rejection cannot race a duplicate's approval.
            policy = connection.execute(
                "SELECT 1 FROM ingest.conversations WHERE id = %s "
                "AND enabled AND knowledge_enabled FOR NO KEY UPDATE",
                (conversation,),
            ).fetchone()
            if policy is None:
                raise CandidateNotFound("No candidate matches this conversation and reference")
            row = connection.execute(
                "SELECT id, subject, body, status, source_redacted, "
                "updated_at, decided_at, revision "
                "FROM knowledge.candidates "
                "WHERE conversation_id = %s AND ref = %s FOR UPDATE",
                (conversation, ref),
            ).fetchone()
            if row is None:
                raise CandidateNotFound("No candidate matches this conversation and reference")
            if row["source_redacted"]:
                raise InvalidDecision("The candidate source has been deleted")
            previous = row["status"]
            if row["revision"] != expected_revision:
                raise InvalidDecision("The candidate changed since its review")
            stamp = connection.execute("SELECT clock_timestamp() AS checked_at").fetchone()
            if stamp is None:
                raise RuntimeError("Could not read the knowledge review clock")
            cutoff = stamp["checked_at"] - timedelta(days=30)
            if previous == "pending" and row["updated_at"] <= cutoff:
                raise InvalidDecision("The candidate has expired")
            if previous == "rejected" and (
                row["decided_at"] is None or row["decided_at"] <= cutoff
            ):
                raise InvalidDecision("The rejected candidate is outside its review window")
            status = target_status(previous, action)
            content = (
                text.normalized()
                if text is not None
                else CandidateText(row["subject"], row["body"])
            )
            candidate = row["id"]
            if status == "approved":
                self._verify_not_rejected(connection, candidate)
                self._verify_sources(connection, conversation, candidate)
            connection.execute(
                "UPDATE knowledge.candidates SET subject = %s, body = %s, status = %s, "
                "updated_at = %s, revision = revision + 1, "
                "decided_at = CASE WHEN %s IN ('approved', 'rejected') THEN %s ELSE NULL END "
                "WHERE id = %s",
                (
                    content.subject,
                    content.body,
                    status,
                    stamp["checked_at"],
                    status,
                    stamp["checked_at"],
                    candidate,
                ),
            )
            connection.execute(
                "INSERT INTO knowledge.candidate_events "
                "(candidate_id, actor, event, from_status, to_status) "
                "VALUES (%s, 'user', %s, %s, %s)",
                (candidate, action.value, previous, status),
            )
            note = None
            if status == "approved":
                record = connection.execute(
                    "INSERT INTO knowledge.notes "
                    "(candidate_id, conversation_id, origin, subject, body) "
                    "VALUES (%s, %s, 'candidate', %s, %s) RETURNING id",
                    (candidate, conversation, content.subject, content.body),
                ).fetchone()
                if record is None:
                    raise RuntimeError("Could not create the candidate note")
                note = record["id"]
                connection.execute(
                    "INSERT INTO knowledge.sink_deliveries (note_id, sink, op) "
                    "VALUES (%s, 'vault', 'upsert')",
                    (note,),
                )
            return Decision(status, note)

    @staticmethod
    def _verify_not_rejected(connection: psycopg.Connection[DictRow], candidate: UUID) -> None:
        rejected = connection.execute(
            """
            SELECT 1 FROM knowledge.candidates chosen
              JOIN knowledge.candidates other
                ON other.conversation_id = chosen.conversation_id AND other.kind = chosen.kind
               AND other.id <> chosen.id
             WHERE chosen.id = %s AND other.status = 'rejected' AND NOT other.source_redacted
               AND other.decided_at > clock_timestamp() - interval '30 days'
               AND ((chosen.subject, chosen.body) IN
                        ((other.subject, other.body),
                         (other.original_subject, other.original_body))
                    OR (chosen.original_subject, chosen.original_body) IN
                        ((other.subject, other.body),
                         (other.original_subject, other.original_body)))
             LIMIT 1
            """,
            (candidate,),
        ).fetchone()
        if rejected is not None:
            raise InvalidDecision("Matching text was rejected. Undo that rejection first")

    @staticmethod
    def _verify_sources(
        connection: psycopg.Connection[DictRow], conversation: UUID, candidate: UUID
    ) -> None:
        total = connection.execute(
            """
            SELECT count(*) FILTER (WHERE proof.source_version_set) AS linked,
                   count(*) FILTER (
                       WHERE source.body_enc IS NULL
                          OR (citation.message_id IS NOT NULL
                              AND proof.source_version_set IS DISTINCT FROM true)
                   ) AS unavailable
              FROM knowledge.candidate_source_privacy history
              LEFT JOIN knowledge.candidate_dependencies proof
                ON proof.candidate_id = history.candidate_id
               AND proof.message_id = history.message_id
              LEFT JOIN knowledge.candidate_sources citation
                ON citation.candidate_id = history.candidate_id
               AND citation.message_id = history.message_id
              LEFT JOIN ingest.messages source
                ON source.id = history.message_id AND source.conversation_id = %s
             WHERE history.candidate_id = %s
            """,
            (conversation, candidate),
        ).fetchone()
        if total is None or not total["linked"]:
            raise InvalidDecision("The candidate has no available sources")
        if total["unavailable"]:
            raise InvalidDecision("The candidate has unavailable sources")
        available = connection.execute(
            """
            SELECT source.id
              FROM knowledge.candidate_dependencies link
              JOIN ingest.messages source ON source.id = link.message_id
               AND source.conversation_id = %s AND source.body_enc IS NOT NULL
             WHERE link.candidate_id = %s AND link.source_version_set
               AND source.edited_at IS NOT DISTINCT FROM link.source_edited_at
               AND source.quote_author_key IS NOT DISTINCT FROM link.source_quote_author_key
               AND source.quote_ts_ms IS NOT DISTINCT FROM link.source_quote_ts_ms
             ORDER BY source.id
            """,
            (conversation, candidate),
        ).fetchall()
        if len(available) != total["linked"]:
            raise InvalidDecision("The candidate has unavailable sources")

    def expire(self, *, limit: int = 100) -> int:
        if type(limit) is not int or not 1 <= limit <= 500:
            raise ValueError("Invalid candidate expiry batch size")
        with psycopg.connect(
            self._url, connect_timeout=3, options="-c statement_timeout=5000"
        ) as txn:
            return txn.execute(
                """
                WITH due AS (
                    SELECT id, status FROM knowledge.candidates
                     WHERE NOT source_redacted AND (
                          (status = 'pending' AND updated_at <= now() - interval '30 days')
                       OR (status = 'rejected' AND decided_at <= now() - interval '30 days'
                          AND (subject <> '' OR body <> '' OR original_subject IS NOT NULL
                               OR original_body IS NOT NULL))
                     )
                     ORDER BY updated_at, id LIMIT %s FOR UPDATE SKIP LOCKED
                ), expired AS (
                    UPDATE knowledge.candidates candidate
                       SET status = CASE WHEN due.status = 'pending'
                                         THEN 'expired' ELSE 'rejected' END,
                           subject = '', body = '', original_subject = NULL, original_body = NULL,
                           updated_at = now(), revision = revision + 1
                      FROM due WHERE candidate.id = due.id
                    RETURNING candidate.id, due.status AS previous, candidate.status
                )
                INSERT INTO knowledge.candidate_events
                    (candidate_id, actor, event, from_status, to_status)
                SELECT id, 'system',
                       CASE WHEN previous = 'pending' THEN 'expire' ELSE 'retention_trimmed' END,
                       previous, status FROM expired
                """,
                (limit,),
            ).rowcount
