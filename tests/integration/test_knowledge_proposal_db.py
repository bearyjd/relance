import asyncio
import os
import secrets
from datetime import UTC, datetime
from functools import partial
from typing import Any
from uuid import UUID, uuid4

import httpx2
import psycopg
import pytest
from psycopg import sql
from psycopg.rows import dict_row

from relance.db.fields import FieldProtector
from relance.db.migrate import migrate
from relance.extraction.fake import FakeLLM
from relance.extraction.provider import ExtractionInput
from relance.extraction.queue import ExtractionQueue, collect_events
from relance.extraction.reader import IngestReader, Snapshot
from relance.ingest.app import create_app
from relance.ingest.store import IngestStore
from relance.knowledge import proposals
from relance.knowledge.candidates import (
    Action,
    CandidateStore,
    CandidateText,
    InvalidDecision,
)
from relance.knowledge.dispatch import (
    Deferred,
    PendingResponse,
    SubmissionPermit,
    SubmissionRefused,
)
from relance.knowledge.proposals import StaleKnowledgeSources, propose


def test_knowledge_uses_one_trusted_snapshot_and_retains_uncited_dependencies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    url = os.environ["DATABASE_URL"]
    migrate(url)
    ingest = IngestStore(
        url, FieldProtector(secrets.token_bytes(32)), UUID("00000000-0000-4000-8000-000000000001")
    )
    sender = str(uuid4())
    scope = ingest.enable(sender, "direct", "Synthetic extraction review", knowledge=True)
    body = "We decided to use the synthetic fixture"
    sent = int(datetime.now(UTC).timestamp() * 1000) - 10_000
    context = ingest.ingest(
        {"sourceUuid": sender, "dataMessage": {"timestamp": sent - 1, "message": "Earlier fixture"}}
    )
    source = ingest.ingest(
        {"sourceUuid": sender, "dataMessage": {"timestamp": sent, "message": body}}
    )
    assert source is not None and context is not None
    token = secrets.token_hex(24)
    transport = httpx2.ASGITransport(app=create_app(ingest, token))

    class EditingReader(IngestReader):
        async def snapshot(self, conversation: UUID, ids: set[UUID]) -> Snapshot | None:
            captured = await super().snapshot(conversation, ids)
            assert captured is not None and captured.messages[0].text == "Earlier fixture"
            ingest.ingest(
                {
                    "sourceUuid": sender,
                    "editMessage": {
                        "targetSentTimestamp": sent - 1,
                        "dataMessage": {"timestamp": sent + 2, "message": "Changed fixture"},
                    },
                }
            )
            return captured

    class LockCheckingProvider:
        async def submit(
            self, request: ExtractionInput, permit: SubmissionPermit
        ) -> PendingResponse:
            with psycopg.connect(url) as competing, pytest.raises(psycopg.errors.LockNotAvailable):
                competing.execute(
                    "SELECT id FROM ingest.conversations WHERE id = %s FOR UPDATE NOWAIT", (scope,)
                )
            permit.send(lambda: None)
            return Deferred(partial(self.respond, request))

        async def respond(self, request: ExtractionInput) -> object:
            assert request["context"][0]["text"] == "Changed fixture"
            await asyncio.sleep(0.2)
            with psycopg.connect(url) as competing:
                competing.execute(
                    "SELECT id FROM ingest.conversations WHERE id = %s FOR UPDATE NOWAIT", (scope,)
                )
            return await FakeLLM().extract(request)

    class NeverDispatch:
        async def submit(
            self, request: ExtractionInput, permit: SubmissionPermit
        ) -> PendingResponse:
            raise AssertionError("A stale prompt was dispatched")

    class StalledProvider:
        async def submit(
            self, request: ExtractionInput, permit: SubmissionPermit
        ) -> PendingResponse:
            await asyncio.Event().wait()
            raise AssertionError("Expected the provider call to time out")

    class SessionLosingProvider:
        async def submit(
            self, request: ExtractionInput, permit: SubmissionPermit
        ) -> PendingResponse:
            with psycopg.connect(url) as operator:
                operator.execute(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                    "WHERE datname = current_database() AND state = 'idle in transaction'"
                )
                operator.execute("SELECT pg_sleep(0.2)")
            permit.send(lambda: leaked.append(True))
            raise AssertionError("A prompt was sent without the lock")

    leaked: list[bool] = []

    async def exercise() -> None:
        reader = IngestReader("http://ingest", token, transport=transport)
        try:
            editing = EditingReader("http://ingest", token, transport=transport)
            try:
                with pytest.raises(StaleKnowledgeSources, match="source changed"):
                    await propose(url, editing, NeverDispatch(), scope, {source}, timezone="UTC")
            finally:
                await editing.aclose()

            with monkeypatch.context() as change:
                change.setattr(proposals, "SUBMIT_SECONDS", 0.05)
                with pytest.raises(TimeoutError):
                    await propose(url, reader, StalledProvider(), scope, {source}, timezone="UTC")
            with psycopg.connect(url) as competing:
                competing.execute(
                    "SELECT id FROM ingest.conversations WHERE id = %s FOR UPDATE NOWAIT", (scope,)
                )
            with pytest.raises((SubmissionRefused, psycopg.OperationalError)):
                await propose(url, reader, SessionLosingProvider(), scope, {source}, timezone="UTC")
            assert leaked == []

            commit = proposals._commit

            def withdraw_then_restore(*args: Any) -> int:
                assert ingest.set_knowledge(scope, False)
                assert ingest.set_knowledge(scope, True)
                return commit(*args)

            with monkeypatch.context() as change:
                change.setattr(proposals, "_commit", withdraw_then_restore)
                with pytest.raises(StaleKnowledgeSources, match="consent changed"):
                    await propose(
                        url, reader, LockCheckingProvider(), scope, {source}, timezone="UTC"
                    )

            assert (
                await propose(url, reader, LockCheckingProvider(), scope, {source}, timezone="UTC")
                == 1
            )
            assert await propose(url, reader, FakeLLM(), scope, {source}, timezone="UTC") == 0
            stale = ingest.ingest(
                {
                    "sourceUuid": sender,
                    "dataMessage": {
                        "timestamp": sent + 1,
                        "message": "We decided to expire this synthetic note",
                    },
                }
            )
            assert stale is not None
            assert await propose(url, reader, FakeLLM(), scope, {stale}, timezone="UTC") == 1
            with psycopg.connect(url) as connection:
                connection.execute(
                    "UPDATE knowledge.candidates SET updated_at = now() - interval '31 days' "
                    "WHERE conversation_id = %s AND body LIKE %s",
                    (scope, "%expire this%"),
                )
            assert await propose(url, reader, FakeLLM(), scope, {stale}, timezone="UTC") == 0
            assert CandidateStore(url).expire() >= 1
            assert await propose(url, reader, FakeLLM(), scope, {stale}, timezone="UTC") == 0
            with psycopg.connect(url) as connection:
                # Ordinary staging records the digest of the cited quote revision.
                recorded = connection.execute(
                    "SELECT count(*), count(*) FILTER (WHERE offer.quote_digest IS NOT NULL "
                    "AND offer.quote_digest = knowledge.quote_digest("
                    "message.quote_author_key, message.quote_ts_ms)) "
                    "FROM knowledge.candidate_offers offer "
                    "JOIN knowledge.candidates candidate ON candidate.id = offer.candidate_id "
                    "JOIN ingest.messages message ON message.id = offer.message_id "
                    "WHERE offer.message_id = %s AND candidate.conversation_id = %s",
                    (stale, scope),
                ).fetchone()
                assert recorded is not None and recorded[0] > 0 and recorded[0] == recorded[1]
                connection.execute(
                    "UPDATE ingest.messages SET quote_ts_ms = 1 WHERE id = %s", (stale,)
                )
                connection.execute(
                    "UPDATE knowledge.candidate_offers SET quote_digest = NULL "
                    "WHERE message_id = %s",
                    (stale,),
                )
            # An offer without a digest matches on edit time alone.
            assert await propose(url, reader, FakeLLM(), scope, {stale}, timezone="UTC") == 0
            with psycopg.connect(url) as connection:
                connection.execute(
                    "UPDATE knowledge.candidate_offers "
                    "SET quote_digest = knowledge.quote_digest(NULL, NULL) WHERE message_id = %s",
                    (stale,),
                )
            assert await propose(url, reader, FakeLLM(), scope, {stale}, timezone="UTC") == 1
            ingest.ingest(
                {
                    "sourceUuid": sender,
                    "editMessage": {
                        "targetSentTimestamp": sent + 1,
                        "dataMessage": {
                            "timestamp": sent + 3,
                            "message": "We decided to revise this synthetic note",
                        },
                    },
                }
            )
            assert await propose(url, reader, FakeLLM(), scope, {stale}, timezone="UTC") == 1
            with psycopg.connect(url) as connection:
                revisions = connection.execute(
                    "SELECT count(*) FROM knowledge.candidate_offers offer "
                    "WHERE offer.message_id = %s",
                    (stale,),
                ).fetchone()
            assert revisions is not None and revisions[0] >= 2
            with psycopg.connect(url) as connection:
                # The conversation has later candidates too, and heap order is not insert order.
                [(candidate, ref)] = connection.execute(
                    "SELECT id, ref FROM knowledge.candidates "
                    "WHERE conversation_id = %s AND body = %s",
                    (scope, body),
                ).fetchall()
                assert set(
                    connection.execute(
                        "SELECT message_id FROM knowledge.candidate_dependencies "
                        "WHERE candidate_id = %s",
                        (candidate,),
                    ).fetchall()
                ) == {(source,), (context,)}
            ingest.ingest(
                {
                    "sourceUuid": sender,
                    "editMessage": {
                        "targetSentTimestamp": sent - 1,
                        "dataMessage": {"timestamp": sent + 4, "message": "Refreshed fixture"},
                    },
                }
            )
            assert await propose(url, reader, FakeLLM(), scope, {source}, timezone="UTC") == 1
            reviews = CandidateStore(url)
            reviews.decide(
                scope,
                ref,
                Action.EDIT,
                expected_revision=2,
                text=CandidateText("Edited fixture", "Owner revised the wording"),
            )
            reviews.decide(scope, ref, Action.REJECT, expected_revision=3)
            replay = ingest.ingest(
                {"sourceUuid": sender, "dataMessage": {"timestamp": sent + 20, "message": body}}
            )
            assert replay is not None and replay != source
            assert await propose(url, reader, FakeLLM(), scope, {replay}, timezone="UTC") == 0
            with psycopg.connect(url) as connection:
                duplicate = connection.execute(
                    "INSERT INTO knowledge.candidates (kind, conversation_id, subject, body, "
                    "confidence, original_subject, original_body) "
                    "SELECT kind, conversation_id, original_subject, original_body, confidence, "
                    "original_subject, original_body FROM knowledge.candidates WHERE id = %s "
                    "RETURNING ref",
                    (candidate,),
                ).fetchone()
            assert duplicate is not None
            with psycopg.connect(url) as connection:
                for table in ("candidate_sources", "candidate_dependencies"):
                    connection.execute(
                        sql.SQL(
                            "INSERT INTO knowledge.{table} (candidate_id, message_id, "
                            "source_version_set, source_edited_at, source_quote_author_key, "
                            "source_quote_ts_ms) SELECT copy.id, link.message_id, "
                            "link.source_version_set, link.source_edited_at, "
                            "link.source_quote_author_key, link.source_quote_ts_ms "
                            "FROM knowledge.{table} link, knowledge.candidates copy "
                            "WHERE link.candidate_id = %s AND copy.ref = %s "
                            "AND copy.conversation_id = %s"
                        ).format(table=sql.Identifier(table)),
                        (candidate, duplicate[0], scope),
                    )
            with pytest.raises(InvalidDecision, match="was rejected"):
                reviews.decide(scope, duplicate[0], Action.APPROVE, expected_revision=1)
            reviews.decide(scope, ref, Action.UNDO, expected_revision=4)
            with psycopg.connect(url, row_factory=dict_row) as reviewer:
                with reviewer.transaction():
                    trial = reviews.decide(
                        scope,
                        duplicate[0],
                        Action.APPROVE,
                        expected_revision=1,
                        transaction=reviewer,
                    )
                    assert trial.status == "approved"
                    raise psycopg.Rollback()
            approved = reviews.decide(scope, ref, Action.APPROVE, expected_revision=5)
            assert approved.note is not None
            with psycopg.connect(url) as connection:
                connection.execute(
                    "INSERT INTO knowledge.sink_deliveries (note_id, sink, op, status, target_ref) "
                    "VALUES (%s, 'vault', 'upsert', 'done', 'fixture-a'), "
                    "(%s, 'vault', 'upsert', 'done', 'fixture-b'), "
                    "(%s, 'vault', 'retract', 'pending', 'fixture-a')",
                    (approved.note, approved.note, approved.note),
                )
            ingest.ingest(
                {
                    "sourceUuid": sender,
                    "dataMessage": {
                        "timestamp": sent + 8,
                        "remoteDelete": {"timestamp": sent + 8, "targetTimestamp": sent - 1},
                    },
                }
            )
            await collect_events(ExtractionQueue(url), reader)
            with psycopg.connect(url) as connection:
                assert connection.execute(
                    "SELECT status, original_body FROM knowledge.candidates WHERE id = %s",
                    (candidate,),
                ).fetchone() == ("retracted", None)
                assert connection.execute(
                    "SELECT body, source_redacted FROM knowledge.notes WHERE id = %s",
                    (approved.note,),
                ).fetchone() == ("", True)
                deliveries = connection.execute(
                    "SELECT target_ref FROM knowledge.sink_deliveries "
                    "WHERE note_id = %s AND op = 'retract'",
                    (approved.note,),
                ).fetchall()
                assert len(deliveries) == 3
                assert set(deliveries) == {(None,), ("fixture-a",), ("fixture-b",)}
        finally:
            await reader.aclose()

    try:
        asyncio.run(exercise())
    finally:
        with psycopg.connect(url) as connection:
            connection.execute(
                "DELETE FROM knowledge.sink_deliveries USING knowledge.notes note "
                "WHERE note_id = note.id AND note.conversation_id = %s",
                (scope,),
            )
            connection.execute(
                "DELETE FROM knowledge.candidates WHERE conversation_id = %s", (scope,)
            )
            connection.execute("DELETE FROM ingest.events WHERE conversation_id = %s", (scope,))
            connection.execute("DELETE FROM ingest.conversations WHERE id = %s", (scope,))
