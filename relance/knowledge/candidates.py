"""Owner-controlled knowledge decisions and transactional vault delivery records."""

from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime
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

    def __init__(self, message: str, *, code: str = "invalid") -> None:
        super().__init__(message)
        self.code = code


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
        content = text.normalized() if text is not None else None
        with context as connection, connection.transaction():
            row = connection.execute(
                "SELECT status, note_id, code, refusal "
                "FROM knowledge.decide_candidate(%s, %s, %s, %s, %s, %s)",
                (
                    conversation,
                    ref,
                    action.value,
                    expected_revision,
                    content.subject if content is not None else None,
                    content.body if content is not None else None,
                ),
            ).fetchone()
        if row is None:
            raise RuntimeError("The candidate decision returned no result")
        if row["code"] == "not_found":
            raise CandidateNotFound(row["refusal"])
        if row["code"] is not None:
            raise InvalidDecision(row["refusal"], code=row["code"])
        return Decision(row["status"], row["note_id"])

    def expire(self, *, limit: int = 100, now: datetime | None = None) -> int:
        if type(limit) is not int or not 1 <= limit <= 500:
            raise ValueError("Invalid candidate expiry batch size")
        if now is not None and now.utcoffset() is None:
            raise ValueError("Candidate expiry needs an aware time")
        with psycopg.connect(
            self._url, connect_timeout=3, options="-c statement_timeout=5000"
        ) as txn:
            return txn.execute(
                """
                WITH due AS (
                    SELECT id, status FROM knowledge.candidates
                     WHERE NOT source_redacted AND (
                          (status = 'pending' AND updated_at
                             <= COALESCE(%(now)s::timestamptz, now()) - interval '30 days')
                       OR (status = 'rejected' AND decided_at
                             <= COALESCE(%(now)s::timestamptz, now()) - interval '30 days'
                          AND (subject <> '' OR body <> '' OR original_subject IS NOT NULL
                               OR original_body IS NOT NULL))
                     )
                     ORDER BY updated_at, id LIMIT %(limit)s FOR UPDATE SKIP LOCKED
                ), expired AS (
                    UPDATE knowledge.candidates candidate
                       SET status = CASE WHEN due.status = 'pending'
                                         THEN 'expired' ELSE 'rejected' END,
                           subject = '', body = '', original_subject = NULL, original_body = NULL,
                           updated_at = COALESCE(%(now)s::timestamptz, now()),
                           revision = revision + 1
                      FROM due WHERE candidate.id = due.id
                    RETURNING candidate.id, due.status AS previous, candidate.status
                )
                INSERT INTO knowledge.candidate_events
                    (candidate_id, actor, event, from_status, to_status, at)
                SELECT id, 'system',
                       CASE WHEN previous = 'pending' THEN 'expire' ELSE 'retention_trimmed' END,
                       previous, status, COALESCE(%(now)s::timestamptz, now()) FROM expired
                """,
                {"limit": limit, "now": now},
            ).rowcount
