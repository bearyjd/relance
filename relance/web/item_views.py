"""Owner-only query for the bounded CRM lists."""

import psycopg
from psycopg.rows import DictRow, dict_row

from relance.crm.items import source_revisions

VIEWS = {
    "today": "Today",
    "waiting-on-me": "Waiting on me",
    "waiting-on-them": "Waiting on them",
    "recently-closed": "Recently closed",
}


class ItemViews:
    def __init__(self, url: str) -> None:
        self._url = url

    def list_rows(self, view: str) -> list[DictRow]:
        if view not in VIEWS:
            raise ValueError("Unknown item view")
        return self._rows(view, None)

    def find(self, ref: int) -> list[DictRow]:
        """The numbered item in any state, or nothing if its conversation is not enabled."""
        return self._rows(None, ref)

    def _rows(self, view: str | None, ref: int | None) -> list[DictRow]:
        with psycopg.connect(
            self._url, row_factory=dict_row, connect_timeout=3, options="-c statement_timeout=5000"
        ) as connection:
            connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            rows = connection.execute(
                """
                SELECT item.id, item.ref, item.kind, item.channel, item.status, item.confidence,
                       item.updated_at,
                       CASE WHEN item.source_redacted OR safety.hidden THEN 'Source deleted'
                            ELSE item.summary END AS summary,
                       CASE WHEN NOT safety.hidden THEN item.due_hint END AS due_hint,
                       CASE WHEN NOT safety.hidden THEN item.due_at END AS due_at,
                       item.snoozed_until, item.maybe_done,
                       (item.identity_id IS NOT NULL) AS has_contact,
                       (item.source_redacted OR safety.hidden) AS source_redacted,
                       conversation.id AS conversation_id,
                       conversation.title, COALESCE(src.ids, ARRAY[]::uuid[]) AS source_ids
                  FROM crm.items item
                  JOIN ingest.conversations conversation ON conversation.id = item.conversation_id
                  CROSS JOIN LATERAL (
                      SELECT EXISTS (
                          SELECT 1 FROM crm.item_source_privacy link
                          LEFT JOIN ingest.messages message
                            ON message.id = link.message_id
                           AND message.conversation_id = conversation.id
                         WHERE link.item_id = item.id
                           AND (message.id IS NULL OR message.erased_reason = 'remote')
                      ) AS hidden
                  ) safety
                  LEFT JOIN LATERAL (
                      SELECT array_agg(source.id ORDER BY source.sent_ts_ms, source.id) AS ids
                        FROM (
                            SELECT message.id, message.sent_ts_ms
                              FROM crm.item_sources link
                              JOIN ingest.messages message ON message.id = link.message_id
                             WHERE link.item_id = item.id
                               AND message.conversation_id = conversation.id
                             ORDER BY message.sent_ts_ms, message.id LIMIT 10
                        ) source
                  ) src ON NOT item.source_redacted AND NOT safety.hidden
                 WHERE conversation.enabled AND (
                       item.ref = %(ref)s::bigint
                    OR (%(view)s = 'today' AND (item.status = 'open'
                        OR (item.status = 'snoozed' AND item.snoozed_until <= now())))
                    OR (%(view)s = 'waiting-on-me'
                        AND item.kind IN ('ask', 'commitment', 'question')
                        AND item.status IN ('open', 'snoozed'))
                    OR (%(view)s = 'waiting-on-them' AND item.kind = 'waiting_on_them'
                        AND item.status IN ('open', 'snoozed'))
                    OR (%(view)s = 'recently-closed' AND item.status IN ('done', 'dismissed')
                        AND item.closed_at >= now() - interval '7 days')
                 )
                 ORDER BY CASE WHEN %(view)s = 'recently-closed' THEN item.closed_at END DESC,
                          item.score DESC, item.created_at, item.ref
                 LIMIT 101
                """,
                {"view": view, "ref": ref},
            ).fetchall()
            revisions = source_revisions(connection, [row["id"] for row in rows])
            for row in rows:
                row["source_revision"] = revisions[row.pop("id")]
            return rows
