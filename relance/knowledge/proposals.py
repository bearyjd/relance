"""Persist scoped knowledge candidates and the source versions reviewed by the model."""

import asyncio
import select
from collections.abc import Sequence
from copy import deepcopy
from datetime import UTC, datetime
from functools import partial
from uuid import UUID

import psycopg
from psycopg.pq import TransactionStatus
from psycopg.rows import DictRow, dict_row

from relance.extraction.output import Knowledge, validate_output
from relance.extraction.reader import IngestReader
from relance.extraction.window import build_window
from relance.ingest.versions import (
    SOURCES,
    StaleSources,
    sources_changed,
)
from relance.ingest.versions import SourceRevision as SourceRevision
from relance.knowledge.dispatch import (
    KnowledgeTransport,
    PendingResponse,
    SubmissionPermit,
    SubmissionRefused,
    abandon,
    release,
)

Connection = psycopg.Connection[DictRow]


# The conversation lock is held only until the prompt is handed off. The response has its
# own budget. The server-side idle limit releases the lock even if the event loop stalls.
SUBMIT_SECONDS = 4
RESPONSE_SECONDS = 90
CONNECTION_OPTIONS = "-c statement_timeout=5000 -c idle_in_transaction_session_timeout=5000"
CONSENT = (
    "SELECT knowledge_generation FROM ingest.conversations "
    "WHERE id = %s AND enabled AND knowledge_enabled"
)


class StaleKnowledgeSources(StaleSources):
    """The supplied knowledge request no longer matches current ingest state."""


async def propose(
    url: str,
    reader: IngestReader,
    transport: KnowledgeTransport,
    conversation: UUID,
    fresh_ids: set[UUID],
    *,
    timezone: str,
) -> int:
    """Submit only a trusted scoped snapshot and commit the result for its original revisions."""
    snapshot = await reader.snapshot(conversation, fresh_ids)
    if snapshot is None or not snapshot.policy.knowledge_enabled:
        return 0
    # Knowledge staging uses no item summaries or examples until those sources can supply
    # their own complete privacy lineage.
    window = build_window(snapshot, fresh_ids, [], timezone=timezone)
    if snapshot.knowledge_generation is None:
        raise StaleKnowledgeSources("Knowledge consent generation is unavailable")
    generation = snapshot.knowledge_generation
    versions = {
        alias: SourceRevision(src.message_id, src.edited_at, src.quote_author, src.quote_timestamp)
        for alias, src in window.sources.items()
    }
    by_id = {source.id: source for source in versions.values()}
    clock = asyncio.get_running_loop().time
    submission: asyncio.Future[PendingResponse] | None = None
    pending: PendingResponse | None = None
    response: asyncio.Future[object] | None = None
    permit: SubmissionPermit | None = None
    try:
        async with await psycopg.AsyncConnection.connect(
            url, row_factory=dict_row, connect_timeout=3, options=CONNECTION_OPTIONS
        ) as connection:
            await connection.set_isolation_level(psycopg.IsolationLevel.READ_COMMITTED)
            scope = await (
                await connection.execute(CONSENT + " FOR NO KEY UPDATE", (conversation,))
            ).fetchone()
            _check_consent(scope, generation)
            # Start the deadline before the last locked read. The server's idle limit starts
            # after that read, so the permit always expires before the server can unlock.
            deadline = clock() + SUBMIT_SECONDS
            actual = await (
                await connection.execute(SOURCES, (conversation, list(by_id)))
            ).fetchall()
            _check_sources(actual, by_id)
            permit = SubmissionPermit(deadline, partial(_session_held, connection))
            submission = asyncio.ensure_future(transport.submit(deepcopy(window.prompt), permit))
            pending = await _acknowledged(submission, permit)
        # The response starts after the lock is released, on a deadline fixed at handoff.
        response = asyncio.ensure_future(pending.receive())
        output = await _receive(response, permit.sent_at + RESPONSE_SECONDS)
    finally:
        if permit is not None:
            permit.close()
        if pending is None and submission is not None:
            abandon(submission)
        await release(pending, response)
    proposals = validate_output(output, window.prompt, crm_enabled=False).knowledge
    if not proposals:
        return 0
    return await asyncio.to_thread(_commit, url, conversation, generation, versions, proposals)


def _session_held(connection: "psycopg.AsyncConnection[DictRow]") -> bool:
    """Whether the locking session still looks alive, without yielding to the event loop.

    An idle session receives nothing unless the server is ending it, so readable data fails
    closed.
    """
    if connection.closed or connection.info.transaction_status != TransactionStatus.INTRANS:
        return False
    return not select.select([connection.fileno()], [], [], 0)[0]


async def _acknowledged(
    submission: "asyncio.Future[PendingResponse]", permit: SubmissionPermit
) -> PendingResponse:
    """Return once the handoff is acknowledged, or revoke the permit at its deadline.

    This never waits for cancellation, so the caller can release the lock on time.
    """
    clock = asyncio.get_running_loop().time
    try:
        done, _ = await asyncio.wait({submission}, timeout=max(0, permit.deadline - clock()))
        if not done or clock() >= permit.deadline:
            raise TimeoutError("The knowledge prompt was not acknowledged in time")
        pending = submission.result()
        if not permit.used:
            pending.close()
            raise SubmissionRefused("The transport did not send through its permit")
        return pending
    finally:
        permit.close()


async def _receive(response: "asyncio.Future[object]", deadline: float) -> object:
    clock = asyncio.get_running_loop().time
    done, _ = await asyncio.wait({response}, timeout=max(0, deadline - clock()))
    if not done or clock() >= deadline:
        raise TimeoutError("The knowledge response arrived too late")
    return response.result()


def _check_consent(scope: DictRow | None, generation: int) -> None:
    if scope is None or scope["knowledge_generation"] != generation:
        raise StaleKnowledgeSources("Knowledge consent changed")


def _check_sources(actual: list[DictRow], expected: dict[UUID, SourceRevision]) -> None:
    if sources_changed(actual, expected):
        raise StaleKnowledgeSources("A knowledge extraction source changed")


def _commit(
    url: str,
    conversation: UUID,
    generation: int,
    versions: dict[str, SourceRevision],
    proposals: list[Knowledge],
) -> int:
    by_id = {source.id: source for source in versions.values()}
    with psycopg.connect(
        url, row_factory=dict_row, connect_timeout=3, options=CONNECTION_OPTIONS
    ) as connection:
        isolation = connection.execute("SHOW transaction_isolation").fetchone()
        if isolation is None or isolation["transaction_isolation"] != "read committed":
            raise StaleKnowledgeSources("Knowledge storage requires read committed isolation")
        enabled = connection.execute(CONSENT + " FOR UPDATE", (conversation,)).fetchone()
        _check_consent(enabled, generation)
        actual = connection.execute(SOURCES, (conversation, list(by_id))).fetchall()
        _check_sources(actual, by_id)
        return stage_proposals(connection, conversation, versions, proposals, list(by_id.values()))


def stage_proposals(
    connection: Connection,
    conversation: UUID,
    versions: dict[str, SourceRevision],
    proposals: list[Knowledge],
    dependencies: list[SourceRevision],
    fresh: Sequence[SourceRevision] = (),
) -> int:
    """Store proposals once the caller holds the conversation lock and has checked its sources.

    Dependencies list every message the model could see, including uncited ones. Fresh lists the
    new input this pass acknowledges. Only then can a later pass be recognized as a re-run.
    """
    usable = [
        (proposal, [versions[alias] for alias in proposal.sources])
        for proposal in proposals
        if proposal.subject.strip() and proposal.text.strip()
    ]
    # Decide this before storing anything: one message can carry several facts.
    replayed = [
        bool(fresh) and _replayed(connection, conversation, proposal, sources, fresh)
        for proposal, sources in usable
    ]
    return sum(
        _stage(connection, conversation, proposal, sources, dependencies, fresh, replay)
        for (proposal, sources), replay in zip(usable, replayed, strict=True)
    )


def _stage(
    connection: Connection,
    conversation: UUID,
    proposal: Knowledge,
    sources: list[SourceRevision],
    dependencies: list[SourceRevision],
    fresh: Sequence[SourceRevision] = (),
    replayed: bool = False,
) -> bool:
    """Store a checked proposal while the caller holds the enabled conversation lock."""
    subject, body = proposal.subject.strip(), proposal.text.strip()
    if not sources or not subject or not body:
        raise ValueError("A knowledge proposal requires text and sources")
    ids = [source.id for source in sources]
    existing, cutoff = _match(connection, conversation, proposal.kind, subject, body, ids)
    if _lapsed(connection, conversation, proposal.kind, sources, cutoff) is not None:
        return False
    if existing is not None:
        _cover(connection, existing["id"], fresh)
        if existing["status"] != "pending":
            return False
        return _refresh(connection, existing["id"], sources, dependencies)
    if replayed:
        return False
    if fresh:
        rejected = _lapsed(connection, conversation, proposal.kind, sources, cutoff, rejected=True)
        if rejected is not None:
            _cover(connection, rejected["id"], fresh)
            return False
    created = connection.execute(
        """
        INSERT INTO knowledge.candidates
            (kind, conversation_id, subject, body, confidence, original_subject, original_body)
        VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id
        """,
        (proposal.kind, conversation, subject, body, proposal.confidence, subject, body),
    ).fetchone()
    if created is None:
        raise RuntimeError("Could not insert the knowledge candidate")
    candidate = created["id"]
    _save_sources(connection, candidate, sources)
    _save_dependencies(connection, candidate, dependencies)
    _cover(connection, candidate, fresh)
    connection.execute(
        "INSERT INTO knowledge.candidate_events "
        "(candidate_id, actor, event, from_status, to_status) "
        "VALUES (%s, 'pipeline', 'extract', NULL, 'pending')",
        (candidate,),
    )
    return True


def _cover(connection: Connection, candidate: UUID, fresh: Sequence[SourceRevision]) -> None:
    """Record that this pass took its new messages into account for a candidate."""
    if not fresh:
        return
    connection.execute(
        """
        INSERT INTO knowledge.candidate_extracted_sources (candidate_id, message_id, edited_at)
        SELECT %s, fresh.message_id, fresh.edited_at
          FROM unnest(%s::uuid[], %s::timestamptz[]) AS fresh(message_id, edited_at)
        ON CONFLICT (candidate_id, message_id) DO UPDATE SET edited_at = EXCLUDED.edited_at
        """,
        (candidate, [source.id for source in fresh], [source.edited_at for source in fresh]),
    )


def _replayed(
    connection: Connection,
    conversation: UUID,
    proposal: Knowledge,
    sources: list[SourceRevision],
    fresh: Sequence[SourceRevision],
) -> bool:
    """Whether an earlier pass already reported on this evidence with its current text.

    A model may word or classify it differently, so the match uses revisions, not text.
    """
    new = {source.id for source in fresh}
    subject, body = proposal.subject.strip(), proposal.text.strip()
    ids = [source.id for source in sources]
    covering = connection.execute(
        """
        SELECT prior.kind, prior.status, prior.source_redacted
          FROM knowledge.candidates prior
         WHERE prior.conversation_id = %s
           AND NOT EXISTS (
               SELECT 1 FROM unnest(%s::uuid[], %s::timestamptz[], %s::boolean[])
                        AS cited(message_id, edited_at, is_new)
                WHERE NOT EXISTS (
                    SELECT 1 FROM knowledge.candidate_extracted_sources taken
                     WHERE taken.candidate_id = prior.id AND taken.message_id = cited.message_id
                       AND taken.edited_at IS NOT DISTINCT FROM cited.edited_at
                ) AND (cited.is_new OR NOT EXISTS (
                    SELECT 1 FROM knowledge.candidate_dependencies seen
                     WHERE seen.candidate_id = prior.id AND seen.message_id = cited.message_id
                       AND seen.source_version_set
                       AND seen.source_edited_at IS NOT DISTINCT FROM cited.edited_at
                ))
           )
           AND (EXISTS (
               SELECT 1 FROM knowledge.candidate_offers past
                WHERE past.candidate_id = prior.id AND past.message_id = ANY(%s)
           ) OR (NOT prior.source_redacted AND prior.kind = %s
                 AND ((prior.subject = %s AND prior.body = %s)
                      OR (prior.original_subject = %s AND prior.original_body = %s))))
        """,
        (
            conversation,
            ids,
            [source.edited_at for source in sources],
            [source.id in new for source in sources],
            ids,
            proposal.kind,
            subject,
            body,
            subject,
            body,
        ),
    ).fetchall()
    if any(not prior["source_redacted"] for prior in covering):
        return True
    # Erasure removed the texts. Let the proposal rebuild one the owner had not turned down.
    alike = [prior for prior in covering if prior["kind"] == proposal.kind] or covering
    return bool(alike) and all(prior["status"] in {"rejected", "expired"} for prior in alike)


MATCH_ATTEMPTS = 3


def _eligible(row: DictRow, cutoff: datetime) -> bool:
    if row["status"] == "rejected":
        return bool(row["decided_at"] is not None and row["decided_at"] > cutoff)
    return bool(row["status"] != "pending" or row["updated_at"] > cutoff)


def _match(
    connection: Connection,
    conversation: UUID,
    kind: str,
    subject: str,
    body: str,
    ids: list[UUID],
) -> tuple[DictRow | None, datetime]:
    """Lock the matching candidate and return it with a cutoff taken after the lock.

    Matching may wait for a row lock. If the locked row aged out during the wait, match again
    with the later cutoff, so rejection precedence and live duplicates are both rechecked.
    """
    cutoff = _cutoff(connection)
    for _ in range(MATCH_ATTEMPTS):
        existing = connection.execute(
            """
            SELECT existing.id, existing.status, existing.updated_at, existing.decided_at
              FROM knowledge.candidates existing
             WHERE existing.conversation_id = %s AND existing.kind = %s
               AND NOT existing.source_redacted
               AND (
                 (existing.status = 'rejected'
                   AND existing.decided_at > %s
                   AND ((existing.original_subject = %s AND existing.original_body = %s)
                        OR (existing.subject = %s AND existing.body = %s)))
                 OR (existing.status IN ('pending', 'approved')
                   AND (existing.status <> 'pending'
                        OR existing.updated_at > %s)
                   AND existing.original_subject IS NOT NULL
                   AND existing.subject = %s
                   AND existing.body = %s AND EXISTS (
                     SELECT 1 FROM knowledge.candidate_sources link
                      WHERE link.candidate_id = existing.id AND link.message_id = ANY(%s)
                   ))
               )
             ORDER BY (existing.status = 'rejected') DESC, existing.created_at, existing.id
             LIMIT 1 FOR UPDATE OF existing
            """,
            (
                conversation,
                kind,
                cutoff,
                subject,
                body,
                subject,
                body,
                cutoff,
                subject,
                body,
                ids,
            ),
        ).fetchone()
        cutoff = _cutoff(connection)
        if existing is None or _eligible(existing, cutoff):
            return existing, cutoff
    raise RuntimeError("Knowledge candidates kept expiring during matching")


def _cutoff(connection: Connection) -> datetime:
    """Read when the review window started, in UTC.

    Python compares two times of one zone by their wall clock, which repeats an hour.
    """
    clock = connection.execute(
        "SELECT clock_timestamp() - interval '720 hours' AS cutoff"
    ).fetchone()
    if clock is None:
        raise RuntimeError("Could not read the knowledge review clock")
    cutoff: datetime = clock["cutoff"]
    return cutoff.astimezone(UTC)


def _lapsed(
    connection: Connection,
    conversation: UUID,
    kind: str,
    sources: list[SourceRevision],
    cutoff: datetime,
    *,
    rejected: bool = False,
) -> DictRow | None:
    """Find an expired, or else a rejected, candidate that already offered all of this evidence.

    Expiry erases the text, so the match uses source revisions and retains no content.
    A new or edited source is new evidence.
    """
    return connection.execute(
        """
            SELECT lapsed.id FROM knowledge.candidates lapsed
             WHERE lapsed.conversation_id = %s AND lapsed.kind = %s AND NOT lapsed.source_redacted
               AND ((lapsed.status = 'expired' OR (lapsed.status = 'pending'
                    AND lapsed.updated_at <= %s)) AND NOT %s
                    OR lapsed.status = 'rejected' AND %s)
               AND NOT EXISTS (
                 SELECT 1 FROM unnest(%s::uuid[], %s::timestamptz[], %s::text[], %s::bigint[])
                          AS offered(message_id, edited_at, quote_author, quoted_at)
                  WHERE NOT EXISTS (
                    SELECT 1 FROM knowledge.candidate_offers past
                     WHERE past.candidate_id = lapsed.id
                       AND past.message_id = offered.message_id
                       AND past.source_edited_at IS NOT DISTINCT FROM offered.edited_at
                       AND (past.quote_digest IS NULL OR past.quote_digest =
                            knowledge.quote_digest(offered.quote_author, offered.quoted_at))
                  )
                    -- A citation without a recorded revision needs a later edit to count.
                    AND NOT EXISTS (
                    SELECT 1 FROM knowledge.candidate_sources legacy
                     WHERE legacy.candidate_id = lapsed.id
                       AND legacy.message_id = offered.message_id
                       AND NOT legacy.source_version_set
                       AND (offered.edited_at IS NULL OR offered.edited_at <= lapsed.created_at)
                  )
               )
             LIMIT 1
            """,
        (
            conversation,
            kind,
            cutoff,
            rejected,
            rejected,
            [source.id for source in sources],
            [source.edited_at for source in sources],
            [source.quote_author_key for source in sources],
            [source.quote_ts_ms for source in sources],
        ),
    ).fetchone()


def _refresh(
    connection: Connection,
    candidate: UUID,
    sources: list[SourceRevision],
    dependencies: list[SourceRevision],
) -> bool:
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
    current = connection.execute(
        "SELECT message_id AS id, source_edited_at AS edited_at, "
        "source_quote_author_key AS quote_author_key, source_quote_ts_ms AS quote_ts_ms "
        "FROM knowledge.candidate_dependencies WHERE candidate_id = %s AND source_version_set",
        (candidate,),
    ).fetchall()
    if (
        total is not None
        and total["count"] == len(sources)
        and {SourceRevision(**row) for row in linked} == set(sources)
        and {SourceRevision(**row) for row in current} == set(dependencies)
    ):
        return False
    connection.execute(
        "UPDATE knowledge.candidate_dependencies SET source_version_set = false, "
        "source_edited_at = NULL, source_quote_author_key = NULL, source_quote_ts_ms = NULL "
        "WHERE candidate_id = %s AND source_version_set",
        (candidate,),
    )
    _save_dependencies(connection, candidate, dependencies)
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


def _save_dependencies(
    connection: Connection, candidate: UUID, dependencies: list[SourceRevision]
) -> int:
    return connection.execute(
        """
        INSERT INTO knowledge.candidate_dependencies
            (candidate_id, message_id, source_version_set, source_edited_at,
             source_quote_author_key, source_quote_ts_ms)
        SELECT %s, dep.message_id, true, dep.edited_at, dep.quote_author, dep.quote_at
          FROM unnest(%s::uuid[], %s::timestamptz[], %s::text[], %s::bigint[])
               AS dep(message_id, edited_at, quote_author, quote_at)
        ON CONFLICT (candidate_id, message_id) DO UPDATE SET
            source_version_set = true,
            source_edited_at = EXCLUDED.source_edited_at,
            source_quote_author_key = EXCLUDED.source_quote_author_key,
            source_quote_ts_ms = EXCLUDED.source_quote_ts_ms
        """,
        (
            candidate,
            [d.id for d in dependencies],
            [d.edited_at for d in dependencies],
            [d.quote_author_key for d in dependencies],
            [d.quote_ts_ms for d in dependencies],
        ),
    ).rowcount
