import os
import secrets
from datetime import UTC, datetime
from uuid import UUID, uuid4

import psycopg
import pytest

from relance.db.fields import FieldProtector
from relance.db.migrate import migrate
from relance.extraction.output import Knowledge
from relance.ingest.store import IngestStore
from relance.knowledge import proposals
from relance.knowledge.proposals import SourceRevision


def test_exhausted_matching_rolls_back_every_candidate_in_the_batch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    url = os.environ["DATABASE_URL"]
    migrate(url)
    ingest = IngestStore(
        url, FieldProtector(secrets.token_bytes(32)), UUID("00000000-0000-4000-8000-000000000001")
    )
    sender = str(uuid4())
    scope = ingest.enable(sender, "direct", "Synthetic rematch", knowledge=True)
    sent = int(datetime.now(UTC).timestamp() * 1000) - 10_000
    message = ingest.ingest(
        {"sourceUuid": sender, "dataMessage": {"timestamp": sent, "message": "Fixture"}}
    )
    assert message is not None
    try:
        with psycopg.connect(url) as connection:
            row = connection.execute(
                "SELECT edited_at, quote_author_key, quote_ts_ms FROM ingest.messages "
                "WHERE id = %s",
                (message,),
            ).fetchone()
            generation = connection.execute(
                "SELECT knowledge_generation FROM ingest.conversations WHERE id = %s", (scope,)
            ).fetchone()
            assert row is not None and generation is not None
            existing = connection.execute(
                "INSERT INTO knowledge.candidates (kind, conversation_id, subject, body, "
                "confidence, original_subject, original_body) VALUES ('decision', %s, "
                "'Existing', 'Already staged', 0.9, 'Existing', 'Already staged') RETURNING id",
                (scope,),
            ).fetchone()
            assert existing is not None
            connection.execute(
                "INSERT INTO knowledge.candidate_sources (candidate_id, message_id) "
                "VALUES (%s, %s)",
                (existing[0], message),
            )
        versions = {"m1": SourceRevision(message, *row)}
        batch = [
            Knowledge(
                kind="reference", subject="New", text="Fresh", sources=["m1"], confidence=0.9
            ),
            Knowledge(
                kind="decision",
                subject="Existing",
                text="Already staged",
                sources=["m1"],
                confidence=0.9,
            ),
        ]
        # The second proposal matches a live candidate that keeps aging out, so matching gives up.
        monkeypatch.setattr(proposals, "_eligible", lambda row, cutoff: False)
        with pytest.raises(RuntimeError, match="kept expiring"):
            proposals._commit(url, scope, generation[0], versions, batch)
        with psycopg.connect(url) as connection:
            assert connection.execute(
                "SELECT subject FROM knowledge.candidates WHERE conversation_id = %s",
                (scope,),
            ).fetchall() == [("Existing",)]
            assert connection.execute(
                "SELECT count(*) FROM knowledge.candidate_events event "
                "JOIN knowledge.candidates candidate ON candidate.id = event.candidate_id "
                "WHERE candidate.conversation_id = %s",
                (scope,),
            ).fetchone() == (0,)
    finally:
        with psycopg.connect(url) as cleanup:
            cleanup.execute("DELETE FROM knowledge.candidates WHERE conversation_id = %s", (scope,))
            cleanup.execute("DELETE FROM ingest.events WHERE conversation_id = %s", (scope,))
            cleanup.execute("DELETE FROM ingest.conversations WHERE id = %s", (scope,))
