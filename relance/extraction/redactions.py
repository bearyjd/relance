"""Consume ID-only ingest events to remove deleted content from derivatives."""

from contextlib import nullcontext
from dataclasses import dataclass
from uuid import UUID

import psycopg

REDACTED = "Source deleted"
RETRACTIONS = frozenset({"message.erased", "message.quote_erased"})


@dataclass(frozen=True)
class SourceEvent:
    type: str
    conversation_id: UUID | None
    message_id: UUID | None


class DerivedRedactions:
    """Apply deduplicated redactions from the trusted ingest event stream."""

    def __init__(self, url: str) -> None:
        self._url = url

    def apply(
        self,
        event: SourceEvent,
        *,
        connection: psycopg.Connection[tuple[object, ...]] | None = None,
    ) -> None:
        if event.type not in RETRACTIONS:
            return
        if event.conversation_id is None or event.message_id is None:
            raise ValueError("A retraction event requires conversation and message identifiers")
        context = (
            nullcontext(connection)
            if connection is not None
            else psycopg.connect(self._url, connect_timeout=3, options="-c statement_timeout=5000")
        )
        with context as transaction:
            self._redact_crm(transaction, event.conversation_id, event.message_id)
            self._redact_knowledge(transaction, event.conversation_id, event.message_id)

    @staticmethod
    def _redact_crm(
        connection: psycopg.Connection[tuple[object, ...]], conversation: UUID, message: UUID
    ) -> None:
        connection.execute(
            """
            WITH changed AS (
                UPDATE crm.items item
                   SET summary = %s, due_at = NULL, due_hint = NULL,
                       source_redacted = true, updated_at = now()
                 WHERE item.conversation_id = %s AND NOT item.source_redacted
                   AND EXISTS (
                       SELECT 1 FROM crm.item_source_privacy source
                        WHERE source.item_id = item.id AND source.message_id = %s
                   )
                 RETURNING item.id, item.status
            )
            INSERT INTO crm.item_events (item_id, actor, event, from_status, to_status)
            SELECT id, 'system', 'source_deleted', status, status FROM changed
            """,
            (REDACTED, conversation, message),
        )
        connection.execute(
            """
            DELETE FROM crm.corrections correction
             WHERE correction.conversation_id = %s
               AND (correction.source_message_ids @> ARRAY[%s]::uuid[] OR EXISTS (
                   SELECT 1 FROM crm.item_source_privacy source
                    JOIN crm.items item ON item.id = source.item_id
                    WHERE source.item_id = correction.item_id AND source.message_id = %s
                      AND item.conversation_id = correction.conversation_id
               ))
            """,
            (conversation, message, message),
        )

    @staticmethod
    def _redact_knowledge(
        connection: psycopg.Connection[tuple[object, ...]], conversation: UUID, message: UUID
    ) -> None:
        connection.execute(
            """
            WITH found AS MATERIALIZED (
                SELECT candidate.id, candidate.status
                  FROM knowledge.candidates candidate
                  JOIN knowledge.candidate_source_privacy source
                         ON source.candidate_id = candidate.id
                 WHERE candidate.conversation_id = %s AND source.message_id = %s
                   AND NOT candidate.source_redacted
                 ORDER BY candidate.id FOR UPDATE OF candidate
            ), changed AS (
                UPDATE knowledge.candidates candidate
                   SET subject = %s, body = '', original_subject = NULL, original_body = NULL,
                       source_redacted = true, updated_at = now(),
                       revision = candidate.revision + 1,
                       status = CASE WHEN found.status IN ('pending', 'approved')
                                     THEN 'retracted' ELSE found.status END,
                       decided_at = CASE WHEN found.status IN ('pending', 'approved')
                                         THEN now() ELSE candidate.decided_at END
                  FROM found WHERE candidate.id = found.id
                 RETURNING candidate.id, found.status AS previous, candidate.status
            )
            INSERT INTO knowledge.candidate_events
              (candidate_id, actor, event, from_status, to_status)
            SELECT id, 'system', 'source_deleted', previous, status FROM changed
            """,
            (conversation, message, REDACTED),
        )
        connection.execute(
            """
            WITH redacted AS (
                UPDATE knowledge.notes note
                   SET subject = %s, body = '', source_redacted = true, updated_at = now()
                 WHERE NOT note.source_redacted AND note.origin = 'candidate'
                   AND note.conversation_id = %s
                   AND EXISTS (
                       SELECT 1 FROM knowledge.candidates candidate
                       JOIN knowledge.candidate_source_privacy source
                         ON source.candidate_id = candidate.id
                        WHERE candidate.id = note.candidate_id AND candidate.conversation_id = %s
                          AND source.message_id = %s
                   )
                RETURNING note.id
            ), deliveries AS (
                SELECT DISTINCT entry.note_id, entry.sink, entry.target_ref
                  FROM knowledge.sink_deliveries entry JOIN redacted ON redacted.id = entry.note_id
                 WHERE entry.op = 'upsert'
            ), discarded AS (
                DELETE FROM knowledge.sink_deliveries entry USING redacted
                 WHERE entry.note_id = redacted.id AND entry.op = 'upsert'
                   AND entry.status <> 'done'
            )
            INSERT INTO knowledge.sink_deliveries (note_id, sink, op, target_ref)
            SELECT deliveries.note_id, deliveries.sink, 'retract', deliveries.target_ref
              FROM deliveries
             WHERE NOT EXISTS (
                 SELECT 1 FROM knowledge.sink_deliveries existing
                  WHERE existing.note_id = deliveries.note_id AND existing.sink = deliveries.sink
                    AND existing.op = 'retract'
                    AND existing.target_ref IS NOT DISTINCT FROM deliveries.target_ref
             )
            """,
            (REDACTED, conversation, conversation, message),
        )
