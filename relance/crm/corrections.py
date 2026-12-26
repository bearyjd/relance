"""Encrypted owner feedback scoped to one conversation's available sources."""

from uuid import UUID, uuid4

import psycopg
from psycopg.rows import DictRow, dict_row

from relance.db.fields import FieldProtector, InvalidProtectedField
from relance.db.limits import LIMITS
from relance.extraction.examples import (
    MAX_EXAMPLE_INPUT,
    MAX_EXAMPLES,
    CorrectionExample,
    Feedback,
    ScopedExample,
)
from relance.ingest.versions import SourceRevision


def prune_stale_corrections(
    connection: psycopg.Connection[tuple[object, ...]], conversation: UUID, message: UUID
) -> None:
    """Erase captured examples whose source now has a different revision."""
    connection.execute(
        """
        DELETE FROM crm.corrections correction
         WHERE correction.conversation_id = %s AND EXISTS (
            SELECT 1 FROM crm.correction_sources dependency
            LEFT JOIN ingest.messages source ON source.id = dependency.message_id
             AND source.conversation_id = correction.conversation_id
            WHERE dependency.correction_id = correction.id AND dependency.message_id = %s
              AND (source.body_enc IS NULL
                   OR source.edited_at IS DISTINCT FROM dependency.edited_at
                   OR source.quote_author_key IS DISTINCT FROM dependency.quote_author_key
                   OR source.quote_ts_ms IS DISTINCT FROM dependency.quote_ts_ms)
         )
        """,
        (conversation, message),
    )


def erase_corrections(
    connection: psycopg.Connection[tuple[object, ...]], conversation: UUID, message: UUID
) -> None:
    """Erase captured examples that may quote a message whose text has expired.

    An excerpt comes from a message its item cites. One that the item only depends on stays
    recorded, so that a later delete of it still reaches the example.
    """
    connection.execute(
        "DELETE FROM crm.corrections correction "
        "WHERE conversation_id = %s AND source_message_ids @> ARRAY[%s]::uuid[] "
        "AND (item_id IS NULL OR EXISTS (SELECT 1 FROM crm.item_sources cited "
        "WHERE cited.item_id = correction.item_id AND cited.message_id = %s))",
        (conversation, message, message),
    )


class CorrectionStore:
    def __init__(self, url: str, protector: FieldProtector) -> None:
        self._url = url
        self._protector = protector

    def record(
        self,
        connection: psycopg.Connection[DictRow],
        conversation: UUID,
        ref: int,
        action: Feedback,
        corrected: str,
    ) -> bool:
        if connection.autocommit:
            raise ValueError("Feedback needs the owner action transaction")
        isolation = connection.execute("SHOW transaction_isolation").fetchone()
        if isolation is None or isolation["transaction_isolation"] != "read committed":
            raise ValueError("Feedback needs read committed isolation")
        enabled = connection.execute(
            "SELECT 1 FROM ingest.conversations WHERE id = %s AND enabled FOR SHARE",
            (conversation,),
        ).fetchone()
        if enabled is None:
            return False
        item = connection.execute(
            """
            SELECT item.id, item.identity_id, item.kind FROM crm.items item
             WHERE item.conversation_id = %s AND item.ref = %s AND NOT item.source_redacted
             FOR SHARE OF item
            """,
            (conversation, ref),
        ).fetchone()
        if item is None:
            return False
        capture = connection.execute(
            """
            WITH newest AS (
                SELECT source.id FROM crm.item_sources link JOIN ingest.messages source
                  ON source.id = link.message_id AND source.conversation_id = %s
                 WHERE link.item_id = %s AND source.body_enc IS NOT NULL
                 ORDER BY source.sent_ts_ms DESC, source.id LIMIT 1
            )
            SELECT link.message_id, source.edited_at, source.quote_author_key, source.quote_ts_ms,
                   -- Text the item never cited may have expired: nothing here repeats it. A
                   -- deleted message is different, because the sender asked for that.
                   ((source.body_enc IS NOT NULL
                     OR (source.erased_reason = 'retention' AND cited.message_id IS NULL))
                    AND original.message_id IS NOT NULL
                    AND source.edited_at IS NOT DISTINCT FROM original.edited_at
                    AND source.quote_author_key IS NOT DISTINCT FROM original.quote_author_key
                    AND source.quote_ts_ms IS NOT DISTINCT FROM original.quote_ts_ms) AS available,
                   CASE WHEN source.id = (SELECT id FROM newest)
                        THEN source.body_enc END AS excerpt,
                   source.key_version
              FROM crm.item_source_privacy link
              LEFT JOIN crm.item_sources cited
                ON cited.item_id = link.item_id AND cited.message_id = link.message_id
              LEFT JOIN crm.item_classification_sources original
                ON original.item_id = link.item_id AND original.message_id = link.message_id
              LEFT JOIN ingest.messages source
                ON source.id = link.message_id AND source.conversation_id = %s
             WHERE link.item_id = %s
             ORDER BY link.message_id
            """,
            (conversation, item["id"], conversation, item["id"]),
        ).fetchall()
        original = connection.execute(
            "SELECT count(*) AS count FROM crm.item_classification_sources WHERE item_id = %s",
            (item["id"],),
        ).fetchone()
        if (
            not capture
            or original is None
            or original["count"] != len(capture)
            or any(not row["available"] for row in capture)
        ):
            return False
        latest = next((row for row in capture if row["excerpt"] is not None), None)
        if latest is None:
            return False
        excerpt = self._protector.reveal(
            "message", latest["message_id"], latest["excerpt"], key_version=latest["key_version"]
        )
        if not 1 <= len(excerpt) <= MAX_EXAMPLE_INPUT:
            return False
        sample = CorrectionExample(
            action=action,
            excerpt=excerpt,
            previous=item["kind"],
            corrected=corrected,
        )
        row_id = uuid4()
        connection.execute(
            """
            INSERT INTO crm.corrections
              (id, action, item_id, conversation_id, identity_id, source_message_ids,
               input_enc, wrong_enc, right_enc, key_version)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                row_id,
                sample.action,
                item["id"],
                conversation,
                item["identity_id"],
                [row["message_id"] for row in capture],
                self._protector.protect("correction_input", row_id, sample.excerpt),
                self._protector.protect("correction_wrong", row_id, sample.previous),
                self._protector.protect("correction_right", row_id, sample.corrected),
                self._protector.key_version,
            ),
        )
        connection.execute(
            """
            INSERT INTO crm.correction_sources
                (correction_id, message_id, edited_at, quote_author_key, quote_ts_ms)
            SELECT %s, deps.message_id, deps.edited_at, deps.quote_author_key, deps.quote_ts_ms
              FROM unnest(%s::uuid[], %s::timestamptz[], %s::text[], %s::bigint[])
                   AS deps(message_id, edited_at, quote_author_key, quote_ts_ms)
            """,
            (
                row_id,
                [row["message_id"] for row in capture],
                [row["edited_at"] for row in capture],
                [row["quote_author_key"] for row in capture],
                [row["quote_ts_ms"] for row in capture],
            ),
        )
        return True

    def load(self, conversation: UUID) -> list[ScopedExample]:
        """Return the newest examples of this conversation, never those of another one.

        Only the decision that an item now shows counts, once, so undoing it withdraws the example.
        """
        try:
            return self._load(conversation)
        except (InvalidProtectedField, ValueError):
            raise InvalidProtectedField("Correction examples could not be read") from None

    def _load(self, conversation: UUID) -> list[ScopedExample]:
        with psycopg.connect(self._url, row_factory=dict_row, **LIMITS) as connection:
            # Both reads must see the same corrections.
            connection.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
            rows = connection.execute(
                """
                SELECT correction.id, correction.action, correction.input_enc,
                       correction.wrong_enc, correction.right_enc, correction.key_version
                  FROM crm.corrections correction
                  JOIN crm.items item ON item.id = correction.item_id
                   AND item.conversation_id = correction.conversation_id
                  JOIN ingest.conversations conversation ON conversation.id = item.conversation_id
                 WHERE correction.conversation_id = %s AND conversation.enabled
                   AND ((correction.action = 'done' AND item.status = 'done'
                         AND item.resolution = 'user')
                        OR (item.status = 'dismissed' AND item.dismiss_reason = correction.action))
                   AND NOT EXISTS (
                       SELECT 1 FROM crm.corrections later
                        WHERE later.item_id = item.id AND later.action = correction.action
                          AND (later.created_at, later.id) > (correction.created_at, correction.id)
                   )
                   AND NOT item.source_redacted AND cardinality(correction.source_message_ids) > 0
                   AND cardinality(correction.source_message_ids) = (
                       SELECT count(*) FROM crm.correction_sources
                        WHERE correction_id = correction.id
                   )
                   AND NOT EXISTS (
                      SELECT 1 FROM crm.correction_sources dependency
                      LEFT JOIN ingest.messages source ON source.id = dependency.message_id
                       AND source.conversation_id = conversation.id
                      WHERE dependency.correction_id = correction.id
                        AND (NOT dependency.message_id = ANY(correction.source_message_ids)
                             OR (source.body_enc IS NULL
                                 AND (source.erased_reason IS DISTINCT FROM 'retention'
                                      OR EXISTS (SELECT 1 FROM crm.item_sources cited
                                                  WHERE cited.item_id = item.id
                                                    AND cited.message_id = source.id)))
                             OR source.edited_at IS DISTINCT FROM dependency.edited_at
                             OR source.quote_author_key IS DISTINCT FROM dependency.quote_author_key
                             OR source.quote_ts_ms IS DISTINCT FROM dependency.quote_ts_ms)
                   )
                 ORDER BY correction.created_at DESC, correction.id LIMIT %s
                """,
                (conversation, MAX_EXAMPLES),
            ).fetchall()
            linked = connection.execute(
                """
                SELECT link.correction_id, link.message_id AS id, link.edited_at,
                       link.quote_author_key, link.quote_ts_ms, source.body_enc IS NULL AS expired
                  FROM crm.correction_sources link
                  JOIN ingest.messages source ON source.id = link.message_id
                 WHERE link.correction_id = ANY(%s)
                """,
                ([row["id"] for row in rows],),
            ).fetchall()
        sources: dict[UUID, list[SourceRevision]] = {}
        expired = {link["id"] for link in linked if link.pop("expired")}
        for link in linked:
            sources.setdefault(link.pop("correction_id"), []).append(SourceRevision(**link))
        samples: list[ScopedExample] = []
        for record in rows:
            row_id, version = record["id"], record["key_version"]
            example = CorrectionExample(
                action=record["action"],
                excerpt=self._protector.reveal(
                    "correction_input", row_id, record["input_enc"], key_version=version
                ),
                previous=self._protector.reveal(
                    "correction_wrong", row_id, record["wrong_enc"], key_version=version
                ),
                corrected=self._protector.reveal(
                    "correction_right", row_id, record["right_enc"], key_version=version
                ),
            )
            behind = tuple(sources[row_id])
            gone = frozenset(source.id for source in behind if source.id in expired)
            samples.append(ScopedExample(conversation, example, behind, gone))
        return samples
