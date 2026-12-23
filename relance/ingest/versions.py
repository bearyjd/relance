"""Compare the ingest revisions a model saw with the current ones before a derived write."""

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

import psycopg
from psycopg.rows import DictRow

SOURCES = (
    "SELECT id, edited_at, quote_author_key, quote_ts_ms FROM ingest.messages "
    "WHERE conversation_id = %s AND id = ANY(%s) AND body_enc IS NOT NULL"
)


@dataclass(frozen=True)
class SourceRevision:
    id: UUID
    edited_at: datetime | None
    quote_author_key: str | None
    quote_ts_ms: int | None


class StaleSources(RuntimeError):
    """The extraction input no longer matches current ingest state."""


def sources_changed(actual: list[DictRow], expected: dict[UUID, SourceRevision]) -> bool:
    return len(actual) != len(expected) or any(
        expected.get(row["id"]) != SourceRevision(**row) for row in actual
    )


def verify_sources(
    connection: psycopg.Connection[DictRow], conversation: UUID, expected: list[SourceRevision]
) -> None:
    """Require every revision to be current while the caller holds the conversation lock."""
    by_id = {source.id: source for source in expected}
    rows = connection.execute(SOURCES, (conversation, list(by_id))).fetchall()
    if not by_id or sources_changed(rows, by_id):
        raise StaleSources("An extraction source changed")
