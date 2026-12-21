"""Encrypted owner feedback scoped to one conversation's available sources."""

from uuid import UUID, uuid4

import psycopg
from psycopg.rows import DictRow, dict_row

from relance.db.fields import FieldProtector, InvalidProtectedField
from relance.extraction.examples import (
    MAX_EXAMPLE_ANSWER,
    MAX_EXAMPLE_INPUT,
    MAX_EXAMPLES,
    CorrectionExample,
    Feedback,
)

MAX_FEEDBACK_SOURCES = 30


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
        enabled = connection.execute(
            "SELECT 1 FROM ingest.conversations WHERE id = %s AND enabled FOR SHARE",
            (conversation,),
        ).fetchone()
        if enabled is None:
            return False
        item = connection.execute(
            """
            SELECT item.id, item.identity_id, item.summary FROM crm.items item
             WHERE item.conversation_id = %s AND item.ref = %s AND NOT item.source_redacted
               AND NOT EXISTS (
                   SELECT 1 FROM crm.item_source_privacy link
                   LEFT JOIN ingest.messages source ON source.id = link.message_id
                    AND source.conversation_id = item.conversation_id
                   WHERE link.item_id = item.id AND source.body_enc IS NULL
               )
             FOR SHARE OF item
            """,
            (conversation, ref),
        ).fetchone()
        if item is None:
            return False
        records = connection.execute(
            """
            SELECT link.message_id, source.body_enc, source.key_version
              FROM crm.item_sources link
              LEFT JOIN ingest.messages source
                ON source.id = link.message_id AND source.conversation_id = %s
             WHERE link.item_id = %s
             ORDER BY source.sent_ts_ms DESC, link.message_id
             LIMIT %s
            """,
            (conversation, item["id"], MAX_FEEDBACK_SOURCES + 1),
        ).fetchall()
        if (
            not records
            or len(records) > MAX_FEEDBACK_SOURCES
            or any(row["body_enc"] is None for row in records)
        ):
            return False
        latest = records[0]
        excerpt = self._protector.reveal(
            "message", latest["message_id"], latest["body_enc"], key_version=latest["key_version"]
        )[:MAX_EXAMPLE_INPUT]
        if not excerpt:
            return False
        sample = CorrectionExample(
            action=action,
            excerpt=excerpt,
            previous=item["summary"][:MAX_EXAMPLE_ANSWER],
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
                [row["message_id"] for row in records],
                self._protector.protect("correction_input", row_id, sample.excerpt),
                self._protector.protect("correction_wrong", row_id, sample.previous),
                self._protector.protect("correction_right", row_id, sample.corrected),
                self._protector.key_version,
            ),
        )
        return True

    def load(self, conversation: UUID) -> list[CorrectionExample]:
        try:
            return self._load(conversation)
        except (InvalidProtectedField, ValueError):
            raise InvalidProtectedField("Correction examples could not be read") from None

    def _load(self, conversation: UUID) -> list[CorrectionExample]:
        with psycopg.connect(
            self._url, row_factory=dict_row, connect_timeout=3, options="-c statement_timeout=5000"
        ) as connection:
            rows = connection.execute(
                """
                SELECT correction.id, correction.action, correction.input_enc,
                       correction.wrong_enc, correction.right_enc, correction.key_version
                  FROM crm.corrections correction
                  JOIN crm.items item ON item.id = correction.item_id
                   AND item.conversation_id = correction.conversation_id
                  JOIN ingest.conversations conversation ON conversation.id = item.conversation_id
                 WHERE correction.conversation_id = %s AND conversation.enabled
                   AND NOT item.source_redacted AND cardinality(correction.source_message_ids) > 0
                   AND NOT EXISTS (
                      SELECT 1 FROM crm.item_source_privacy link
                      LEFT JOIN ingest.messages source ON source.id = link.message_id
                       AND source.conversation_id = item.conversation_id
                      WHERE link.item_id = item.id AND source.body_enc IS NULL
                   )
                   AND NOT EXISTS (
                      SELECT 1 FROM unnest(correction.source_message_ids) cited(id)
                      LEFT JOIN ingest.messages source
                        ON source.id = cited.id AND source.conversation_id = conversation.id
                      WHERE source.body_enc IS NULL
                   )
                 ORDER BY correction.created_at DESC, correction.id LIMIT %s
                """,
                (conversation, MAX_EXAMPLES),
            ).fetchall()
        samples: list[CorrectionExample] = []
        for record in rows:
            row_id, version = record["id"], record["key_version"]
            samples.append(
                CorrectionExample(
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
            )
        return samples
