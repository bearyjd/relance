"""Knowledge review and saved notes, read under the conversations' consent locks."""

from collections.abc import Callable
from typing import TypeVar

import psycopg
from psycopg.rows import DictRow

Connection = psycopg.Connection[DictRow]
T = TypeVar("T")
LIMIT = 100

CANDIDATES = """
    SELECT candidate.ref, candidate.kind, candidate.subject, candidate.body,
           candidate.confidence, candidate.status, candidate.revision,
           candidate.conversation_id, citations.ids AS source_ids,
           NOT EXISTS (
               SELECT 1 FROM knowledge.candidate_dependencies proof
                 LEFT JOIN ingest.messages source ON source.id = proof.message_id
                  AND source.conversation_id = candidate.conversation_id
                WHERE proof.candidate_id = candidate.id
                  AND (NOT proof.source_version_set OR source.id IS NULL
                       OR source.edited_at IS DISTINCT FROM proof.source_edited_at
                       OR source.quote_author_key IS DISTINCT FROM proof.source_quote_author_key
                       OR source.quote_ts_ms IS DISTINCT FROM proof.source_quote_ts_ms)
           ) AS current
      FROM knowledge.candidates candidate
      CROSS JOIN LATERAL (
          SELECT array_agg(link.message_id ORDER BY source.sent_ts_ms, link.message_id) AS ids
            FROM knowledge.candidate_sources link
            LEFT JOIN ingest.messages source ON source.id = link.message_id
             AND source.conversation_id = candidate.conversation_id
           WHERE link.candidate_id = candidate.id
      ) citations
     WHERE candidate.conversation_id = ANY(%s) AND NOT candidate.source_redacted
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
     ORDER BY candidate.status, candidate.created_at, candidate.ref
     LIMIT %s
"""

NOTES = """
    SELECT note.subject, note.body, note.origin, note.conversation_id
      FROM knowledge.notes note
     WHERE NOT note.source_redacted
       AND (note.conversation_id IS NULL OR note.conversation_id = ANY(%s))
       AND (note.origin <> 'candidate' OR (
            note.conversation_id = ANY(%s) AND NOT EXISTS (
                SELECT 1 FROM knowledge.candidate_source_privacy history
                  LEFT JOIN ingest.messages source ON source.id = history.message_id
                   AND source.conversation_id = note.conversation_id
                 WHERE history.candidate_id = note.candidate_id
                   AND (source.id IS NULL OR source.body_enc IS NULL)
            )))
     ORDER BY note.created_at DESC, note.id
     LIMIT %s
"""


def _scope(connection: Connection, *, knowledge: bool) -> list[DictRow]:
    """Lock the visible conversations so consent cannot change until the page is drawn."""
    return connection.execute(
        "SELECT id, title, knowledge_enabled FROM ingest.conversations "
        "WHERE enabled AND (knowledge_enabled OR NOT %s) ORDER BY id FOR SHARE",
        (knowledge,),
    ).fetchall()


class KnowledgeViews:
    def render_review(self, connection: Connection, draw: Callable[[list[DictRow], bool], T]) -> T:
        scope = _scope(connection, knowledge=True)
        titles = {row["id"]: row["title"] for row in scope}
        rows = connection.execute(CANDIDATES, (list(titles), LIMIT + 1)).fetchall()
        for row in rows:
            row["title"] = titles[row["conversation_id"]]
        return draw(rows[:LIMIT], len(rows) > LIMIT)

    def render_notes(self, connection: Connection, draw: Callable[[list[DictRow], bool], T]) -> T:
        scope = _scope(connection, knowledge=False)
        titles = {row["id"]: row["title"] for row in scope}
        consented = [row["id"] for row in scope if row["knowledge_enabled"]]
        rows = connection.execute(NOTES, (list(titles), consented, LIMIT + 1)).fetchall()
        for row in rows:
            row["title"] = titles.get(row["conversation_id"])
        return draw(rows[:LIMIT], len(rows) > LIMIT)
