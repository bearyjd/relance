"""Persist scoped knowledge candidates and the source versions reviewed by the model."""

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

import psycopg
from psycopg.rows import DictRow, dict_row

from relance.extraction.output import Knowledge, validate_output
from relance.extraction.provider import ExtractionInput

Connection = psycopg.Connection[DictRow]


@dataclass(frozen=True)
class SourceRevision:
    id: UUID
    edited_at: datetime | None
    quote_author_key: str | None
    quote_ts_ms: int | None


class StaleKnowledgeSources(RuntimeError):
    """The supplied knowledge request no longer matches current ingest state."""


def propose(
    url: str,
    conversation: UUID,
    request: ExtractionInput,
    versions: dict[str, SourceRevision],
    output: object,
) -> int:
    """Validate a knowledge extraction response and apply it in one database transaction."""
    proposals = validate_output(output, request, crm_enabled=False).knowledge
    if not proposals:
        return 0
    messages = request["context"] + request["new"]
    aliases = {row["mid"] for row in messages}
    by_id = {source.id: source for source in versions.values()}
    if (
        request["examples"]
        or aliases != versions.keys()
        or not 0 < len(by_id) == len(aliases) <= 50
    ):
        raise ValueError("Invalid knowledge source manifest")
    with psycopg.connect(
        url, row_factory=dict_row, connect_timeout=3, options="-c statement_timeout=5000"
    ) as connection:
        isolation = connection.execute("SHOW transaction_isolation").fetchone()
        if isolation is None or isolation["transaction_isolation"] != "read committed":
            raise StaleKnowledgeSources("Knowledge storage requires read committed isolation")
        enabled = connection.execute(
            "SELECT 1 FROM ingest.conversations WHERE id = %s "
            "AND enabled AND knowledge_enabled FOR UPDATE",
            (conversation,),
        ).fetchone()
        if enabled is None:
            raise StaleKnowledgeSources("Knowledge consent changed")
        actual = connection.execute(
            "SELECT id, edited_at, quote_author_key, quote_ts_ms FROM ingest.messages "
            "WHERE conversation_id = %s AND id = ANY(%s) AND body_enc IS NOT NULL",
            (conversation, list(by_id)),
        ).fetchall()
        if len(actual) != len(by_id) or any(
            by_id[row["id"]] != SourceRevision(**row) for row in actual
        ):
            raise StaleKnowledgeSources("A knowledge extraction source changed")
        return sum(
            stage(
                connection, conversation, proposal, [versions[alias] for alias in proposal.sources]
            )
            for proposal in proposals
            if proposal.subject.strip() and proposal.text.strip()
        )


def stage(
    connection: Connection, conversation: UUID, proposal: Knowledge, sources: list[SourceRevision]
) -> bool:
    """Store a checked proposal while the caller holds the enabled conversation lock."""
    subject, body = proposal.subject.strip(), proposal.text.strip()
    if not sources or not subject or not body:
        raise ValueError("A knowledge proposal requires text and sources")
    ids = [source.id for source in sources]
    existing = connection.execute(
        """
        SELECT existing.id, existing.status FROM knowledge.candidates existing
         WHERE existing.conversation_id = %s AND existing.kind = %s AND existing.subject = %s
           AND existing.body = %s AND NOT existing.source_redacted
           AND EXISTS (
               SELECT 1 FROM knowledge.candidate_sources link
                WHERE link.candidate_id = existing.id AND link.message_id = ANY(%s)
           )
         ORDER BY existing.created_at, existing.id LIMIT 1 FOR UPDATE OF existing
        """,
        (conversation, proposal.kind, subject, body, ids),
    ).fetchone()
    if existing is not None:
        if existing["status"] != "pending":
            return False
        return _refresh(connection, existing["id"], sources)
    created = connection.execute(
        """
        INSERT INTO knowledge.candidates (kind, conversation_id, subject, body, confidence)
        VALUES (%s, %s, %s, %s, %s) RETURNING id
        """,
        (proposal.kind, conversation, subject, body, proposal.confidence),
    ).fetchone()
    if created is None:
        raise RuntimeError("Could not insert the knowledge candidate")
    candidate = created["id"]
    _save_sources(connection, candidate, sources)
    connection.execute(
        "INSERT INTO knowledge.candidate_events "
        "(candidate_id, actor, event, from_status, to_status) "
        "VALUES (%s, 'pipeline', 'extract', NULL, 'pending')",
        (candidate,),
    )
    return True


def _refresh(connection: Connection, candidate: UUID, sources: list[SourceRevision]) -> bool:
    linked = connection.execute(
        "SELECT message_id AS id, source_edited_at AS edited_at, "
        "source_quote_author_key AS quote_author_key, source_quote_ts_ms AS quote_ts_ms "
        "FROM knowledge.candidate_sources WHERE candidate_id = %s AND source_version_set",
        (candidate,),
    ).fetchall()
    total = connection.execute(
        "SELECT count(*) AS count FROM knowledge.candidate_sources WHERE candidate_id = %s",
        (candidate,),
    ).fetchone()
    if (
        total is not None
        and total["count"] == len(sources)
        and {SourceRevision(**row) for row in linked} == set(sources)
    ):
        return False
    connection.execute(
        "DELETE FROM knowledge.candidate_sources WHERE candidate_id = %s", (candidate,)
    )
    _save_sources(connection, candidate, sources)
    connection.execute(
        "UPDATE knowledge.candidates SET revision = revision + 1, updated_at = clock_timestamp() "
        "WHERE id = %s",
        (candidate,),
    )
    connection.execute(
        "INSERT INTO knowledge.candidate_events "
        "(candidate_id, actor, event, from_status, to_status) "
        "VALUES (%s, 'pipeline', 'refresh', 'pending', 'pending')",
        (candidate,),
    )
    return True


def _save_sources(connection: Connection, candidate: UUID, sources: list[SourceRevision]) -> None:
    with connection.cursor() as cursor:
        cursor.executemany(
            "INSERT INTO knowledge.candidate_sources "
            "(candidate_id, message_id, source_version_set, source_edited_at, "
            "source_quote_author_key, source_quote_ts_ms) VALUES (%s, %s, true, %s, %s, %s)",
            [
                (
                    candidate,
                    source.id,
                    source.edited_at,
                    source.quote_author_key,
                    source.quote_ts_ms,
                )
                for source in sources
            ],
        )
