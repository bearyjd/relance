import asyncio
import os
import secrets
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg.rows import dict_row

from relance.db.fields import FieldProtector
from relance.db.migrate import migrate
from relance.extraction.fake import FakeLLM
from relance.extraction.pipeline import ExtractionPipeline
from relance.extraction.provider import ExtractionInput
from relance.ingest.store import IngestStore
from relance.knowledge.candidates import Action, CandidateStore, InvalidDecision
from relance.knowledge.proposals import SourceRevision, propose


def test_fake_extraction_refreshes_legacy_candidates_and_records_approvable_versions() -> None:
    url = os.environ["DATABASE_URL"]
    migrate(url)
    ingest = IngestStore(
        url,
        FieldProtector(secrets.token_bytes(32)),
        UUID("00000000-0000-4000-8000-000000000001"),
    )
    sender = str(uuid4())
    scope = ingest.enable(sender, "direct", "Synthetic extraction review", knowledge=True)
    body = "We decided to use the synthetic fixture"
    sent = 1760000000000
    source = ingest.ingest(
        {"sourceUuid": sender, "dataMessage": {"timestamp": sent, "message": body}}
    )
    candidate = uuid4()
    assert source is not None
    request: ExtractionInput = {
        "now": "2026-02-03T10:00:00+00:00",
        "timezone": "UTC",
        "conversation": {"type": "direct", "knowledge": True},
        "participants": ["me", "p1"],
        "open_items": [],
        "examples": [],
        "context": [],
        "new": [{"mid": "m1", "from": "p1", "ts": "2026-02-03T10:00:00+00:00", "text": body}],
    }
    evidence = {"m1": SourceRevision(source, None, None, None)}
    result = asyncio.run(ExtractionPipeline(FakeLLM()).extract(request)).model_dump()
    decisions = CandidateStore(url)
    try:
        with psycopg.connect(url) as connection:
            row = connection.execute(
                "INSERT INTO knowledge.candidates "
                "(id, kind, conversation_id, subject, body, confidence) "
                "VALUES (%s, 'decision', %s, 'Conversation', %s, 0.9) RETURNING ref",
                (candidate, scope, body),
            ).fetchone()
            assert row is not None
            ref = row[0]
            connection.execute(
                "INSERT INTO knowledge.candidate_sources VALUES (%s, %s)", (candidate, source)
            )
        assert propose(url, scope, request, evidence, result) == 1
        assert propose(url, scope, request, evidence, result) == 0
        with pytest.raises(InvalidDecision, match="changed since"):
            decisions.decide(scope, ref, Action.APPROVE, expected_revision=1)
        with psycopg.connect(url, row_factory=dict_row) as connection:
            connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            with pytest.raises(InvalidDecision, match="read committed"):
                decisions.decide(
                    scope, ref, Action.APPROVE, expected_revision=2, transaction=connection
                )
        assert decisions.decide(scope, ref, Action.APPROVE, expected_revision=2).note is not None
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
