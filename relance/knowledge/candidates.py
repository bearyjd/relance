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
                # The note and its vault delivery are created only by this function, which
                # repeats the consent, rejection and source checks under the same locks.
                recorded = connection.execute(
                    "SELECT note_id, refusal FROM knowledge.web_record_approval(%s)",
                    (candidate,),
                ).fetchone()
                if recorded is None or recorded["note_id"] is None:
                    refusal = recorded["refusal"] if recorded is not None else None
                    raise InvalidDecision(refusal or "The candidate could not be approved")
                note = recorded["note_id"]
            return Decision(status, note)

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
