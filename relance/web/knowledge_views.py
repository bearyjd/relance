"""Knowledge review and saved notes, read under the conversations' consent locks."""

from collections.abc import Callable
from typing import TypeVar
from uuid import UUID

import psycopg
from psycopg.rows import DictRow

Connection = psycopg.Connection[DictRow]
T = TypeVar("T")
LIMIT = 100

CANDIDATES = """
    SELECT candidate.ref, candidate.kind, candidate.subject, candidate.body,
           candidate.confidence, candidate.status, candidate.revision,
           candidate.conversation_id, citations.ids AS source_ids,
           knowledge.candidate_source_problem(candidate.id, candidate.conversation_id)
               IS NULL AS current
      FROM knowledge.candidates candidate
      CROSS JOIN LATERAL (
          SELECT array_agg(link.message_id ORDER BY source.sent_ts_ms, link.message_id) AS ids
            FROM knowledge.candidate_sources link
            LEFT JOIN ingest.messages source ON source.id = link.message_id
             AND source.conversation_id = candidate.conversation_id
           WHERE link.candidate_id = candidate.id
      ) citations
     WHERE candidate.conversation_id = ANY(%(scope)s) AND NOT candidate.source_redacted
       AND candidate.status = %(status)s
       AND (%(after)s::bigint IS NULL OR (candidate.created_at, candidate.ref) > (
            SELECT cursor.created_at, cursor.ref FROM knowledge.candidates cursor
             WHERE cursor.ref = %(after)s AND cursor.conversation_id = ANY(%(scope)s)))
       AND ((candidate.status = 'pending'
             AND candidate.updated_at > clock_timestamp() - interval '30 days')
            OR (candidate.status = 'rejected'
                AND candidate.decided_at > clock_timestamp() - interval '30 days'))
       AND citations.ids IS NOT NULL
       AND NOT EXISTS (
           SELECT 1 FROM knowledge.candidate_source_privacy history
             LEFT JOIN ingest.messages source ON source.id = history.message_id
              AND source.conversation_id = candidate.conversation_id
            WHERE history.candidate_id = candidate.id
              AND (source.id IS NULL OR source.body_enc IS NULL)
       )
     ORDER BY candidate.created_at, candidate.ref
     LIMIT %(limit)s
"""

NOTES = """
    SELECT note.id, note.subject, note.body, note.origin, note.conversation_id
      FROM knowledge.notes note
     WHERE NOT note.source_redacted
       AND (note.conversation_id IS NULL OR note.conversation_id = ANY(%(scope)s))
       AND (%(after)s::uuid IS NULL OR (note.created_at, note.id) < (
            SELECT cursor.created_at, cursor.id FROM knowledge.notes cursor
             WHERE cursor.id = %(after)s
               AND (cursor.conversation_id IS NULL OR cursor.conversation_id = ANY(%(scope)s))))
       AND (note.origin <> 'candidate' OR (
            note.conversation_id = ANY(%(consented)s) AND EXISTS (
                SELECT 1 FROM knowledge.candidate_source_privacy history
                 WHERE history.candidate_id = note.candidate_id
            ) AND NOT EXISTS (
                SELECT 1 FROM knowledge.candidate_source_privacy history
                  LEFT JOIN ingest.messages source ON source.id = history.message_id
                   AND source.conversation_id = note.conversation_id
                 WHERE history.candidate_id = note.candidate_id
                   AND (source.id IS NULL OR source.body_enc IS NULL)
            )))
     ORDER BY note.created_at DESC, note.id DESC
     LIMIT %(limit)s
"""


def _scope(connection: Connection, *, knowledge: bool) -> list[DictRow]:
    """Lock the visible conversations so consent cannot change until the page is drawn.

    Read committed makes each later query see erasures committed before the lock was granted.
    """
    isolation = connection.execute("SHOW transaction_isolation").fetchone()
    if isolation is None or isolation["transaction_isolation"] != "read committed":
        raise RuntimeError("Knowledge pages require read committed isolation")
    return connection.execute(
        "SELECT id, title, knowledge_enabled FROM ingest.conversations "
        "WHERE enabled AND (knowledge_enabled OR NOT %s) ORDER BY id FOR SHARE",
        (knowledge,),
    ).fetchall()


class KnowledgeViews:
    def render_review(
        self,
        connection: Connection,
        draw: Callable[[list[DictRow], bool], T],
        *,
        status: str = "pending",
        after: int | None = None,
    ) -> T:
        """Draw up to LIMIT candidates in creation order, starting after candidate ``after``."""
        if status not in ("pending", "rejected"):
            raise ValueError("Unknown candidate list")
        scope = _scope(connection, knowledge=True)
        titles = {row["id"]: row["title"] for row in scope}
        rows = connection.execute(
            CANDIDATES,
            {"scope": list(titles), "status": status, "after": after, "limit": LIMIT + 1},
        ).fetchall()
        for row in rows:
            row["title"] = titles[row["conversation_id"]]
            if not row["current"]:
                # A source edit may have removed text the candidate repeats. Show only that it
                # is waiting for a fresh extraction.
                row["subject"] = row["body"] = None
                row["source_ids"] = []
        return draw(rows[:LIMIT], len(rows) > LIMIT)

    def render_notes(
        self,
        connection: Connection,
        draw: Callable[[list[DictRow], bool], T],
        *,
        after: UUID | None = None,
    ) -> T:
        """Draw up to LIMIT notes, newest first, starting after note ``after``."""
        scope = _scope(connection, knowledge=False)
        titles = {row["id"]: row["title"] for row in scope}
        consented = [row["id"] for row in scope if row["knowledge_enabled"]]
        rows = connection.execute(
            NOTES,
            {"scope": list(titles), "consented": consented, "after": after, "limit": LIMIT + 1},
        ).fetchall()
        for row in rows:
            row["title"] = titles.get(row["conversation_id"])
        return draw(rows[:LIMIT], len(rows) > LIMIT)
