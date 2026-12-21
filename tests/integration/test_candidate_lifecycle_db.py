import os
import secrets
from concurrent.futures import ThreadPoolExecutor
from uuid import UUID, uuid4

import psycopg
import pytest

from relance.db.fields import FieldProtector
from relance.db.migrate import migrate
from relance.extraction.redactions import DerivedRedactions, SourceEvent
from relance.ingest.store import IngestStore
from relance.knowledge.candidates import (
    Action,
    CandidateNotFound,
    CandidateStore,
    CandidateText,
    InvalidDecision,
)


def test_knowledge_approval_is_scoped_and_retraction_is_idempotent() -> None:
    url = os.environ["DATABASE_URL"]
    migrate(url)
    store = CandidateStore(url)
    retractions = DerivedRedactions(url)
    owner = UUID("00000000-0000-4000-8000-000000000001")
    ingest = IngestStore(url, FieldProtector(secrets.token_bytes(32)), owner)
    sender = str(uuid4())
    conversation = ingest.enable(sender, "direct", "Synthetic knowledge", knowledge=True)
    candidate = uuid4()
    source = ingest.ingest(
        {"sourceUuid": sender, "dataMessage": {"timestamp": 1760000000000, "message": "Fixture"}}
    )
    assert source is not None
    with psycopg.connect(url) as connection:
        inserted = connection.execute(
            "INSERT INTO knowledge.candidates "
            "(id, kind, conversation_id, subject, body, confidence, updated_at) "
            "VALUES (%s, 'decision', %s, 'Synthetic subject', 'Synthetic description', 0.9, "
            "now() - interval '31 days') RETURNING ref",
            (candidate, conversation),
        ).fetchone()
        assert inserted is not None
        ref = inserted[0]
        connection.execute(
            "INSERT INTO knowledge.candidate_sources VALUES (%s, %s)", (candidate, source)
        )
    try:
        with pytest.raises(CandidateNotFound):
            store.decide(uuid4(), ref, Action.APPROVE)
        with pytest.raises(InvalidDecision):
            store.decide(conversation, ref, Action.EDIT)
        assert ingest.set_knowledge(conversation, False)
        with pytest.raises(CandidateNotFound):
            store.decide(conversation, ref, Action.APPROVE)
        assert ingest.set_knowledge(conversation, True)
        assert store.decide(conversation, ref, Action.REJECT).status == "rejected"
        assert store.decide(conversation, ref, Action.UNDO).status == "pending"
        edited = CandidateText("Synthetic revision", "Edited fixture")
        assert store.decide(conversation, ref, Action.EDIT, text=edited).status == "pending"
        store.expire()
        with ThreadPoolExecutor(max_workers=2) as executor:
            attempts = [
                executor.submit(store.decide, conversation, ref, Action.APPROVE) for _ in (1, 2)
            ]
        results = [attempt.result() for attempt in attempts if attempt.exception() is None]
        assert len(results) == 1 and results[0].note is not None
        assert sum(isinstance(attempt.exception(), InvalidDecision) for attempt in attempts) == 1
        note = results[0].note
        with psycopg.connect(url) as connection:
            assert connection.execute(
                "SELECT subject, body FROM knowledge.notes WHERE id = %s", (note,)
            ).fetchone() == (edited.subject, edited.body)
            assert connection.execute(
                "SELECT sink, op FROM knowledge.sink_deliveries WHERE note_id = %s", (note,)
            ).fetchall() == [("vault", "upsert")]
        event = SourceEvent("message.erased", conversation, source)
        retractions.apply(event)
        retractions.apply(event)
        with pytest.raises(InvalidDecision, match="source has been deleted"):
            store.decide(conversation, ref, Action.UNDO)
        with psycopg.connect(url) as connection:
            assert connection.execute(
                "SELECT status, source_redacted FROM knowledge.candidates WHERE id = %s",
                (candidate,),
            ).fetchone() == ("retracted", True)
            assert connection.execute(
                "SELECT source_redacted, body FROM knowledge.notes WHERE id = %s", (note,)
            ).fetchone() == (True, "")
            assert connection.execute(
                "SELECT sink, op FROM knowledge.sink_deliveries WHERE note_id = %s", (note,)
            ).fetchall() == [("vault", "retract")]
            assert connection.execute(
                "SELECT event FROM knowledge.candidate_events WHERE candidate_id = %s ORDER BY id",
                (candidate,),
            ).fetchall() == [("reject",), ("undo",), ("edit",), ("approve",), ("source_deleted",)]
    finally:
        with psycopg.connect(url) as connection:
            connection.execute(
                "DELETE FROM knowledge.sink_deliveries USING knowledge.notes note "
                "WHERE note_id = note.id AND note.candidate_id = %s",
                (candidate,),
            )
            connection.execute("DELETE FROM knowledge.candidates WHERE id = %s", (candidate,))
            connection.execute(
                "DELETE FROM ingest.events WHERE conversation_id = %s", (conversation,)
            )
            connection.execute("DELETE FROM ingest.conversations WHERE id = %s", (conversation,))
