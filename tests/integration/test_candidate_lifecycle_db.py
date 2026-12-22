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
    candidate, overdue, stale = uuid4(), uuid4(), uuid4()
    source = ingest.ingest(
        {"sourceUuid": sender, "dataMessage": {"timestamp": 1760000000000, "message": "Fixture"}}
    )
    assert source is not None
    with psycopg.connect(url) as connection:
        inserted = connection.execute(
            "INSERT INTO knowledge.candidates "
            "(id, kind, conversation_id, subject, body, confidence, updated_at) "
            "VALUES (%s, 'decision', %s, 'Synthetic subject', 'Synthetic description', 0.9, "
            "now()) RETURNING ref",
            (candidate, conversation),
        ).fetchone()
        assert inserted is not None
        ref = inserted[0]
        connection.execute(
            "INSERT INTO knowledge.candidate_sources "
            "(candidate_id, message_id, source_version_set) "
            "VALUES (%s, %s, true)",
            (candidate, source),
        )
        connection.execute(
            "INSERT INTO knowledge.candidate_dependencies "
            "(candidate_id, message_id, source_version_set) VALUES (%s, %s, true)",
            (candidate, source),
        )
        expired = connection.execute(
            "INSERT INTO knowledge.candidates "
            "(id, kind, conversation_id, subject, body, confidence, updated_at) "
            "VALUES (%s, 'decision', %s, 'Overdue fixture', 'Synthetic', 0.9, "
            "now() - interval '31 days') RETURNING ref, revision",
            (overdue, conversation),
        ).fetchone()
        assert expired is not None
        expired_ref, expired_revision = expired

    def current_revision() -> int:
        with psycopg.connect(url) as connection:
            row = connection.execute(
                "SELECT revision FROM knowledge.candidates WHERE id = %s", (candidate,)
            ).fetchone()
            assert row is not None and isinstance(row[0], int)
            return row[0]

    try:
        with pytest.raises(InvalidDecision, match="has expired"):
            store.decide(
                conversation, expired_ref, Action.APPROVE, expected_revision=expired_revision
            )
        assert store.expire() >= 1
        with pytest.raises(CandidateNotFound):
            store.decide(uuid4(), ref, Action.APPROVE, expected_revision=current_revision())
        with pytest.raises(InvalidDecision):
            store.decide(conversation, ref, Action.EDIT, expected_revision=current_revision())
        assert ingest.set_knowledge(conversation, False)
        with pytest.raises(CandidateNotFound):
            store.decide(conversation, ref, Action.APPROVE, expected_revision=current_revision())
        assert ingest.set_knowledge(conversation, True)
        assert (
            store.decide(
                conversation, ref, Action.REJECT, expected_revision=current_revision()
            ).status
            == "rejected"
        )
        assert (
            store.decide(
                conversation, ref, Action.UNDO, expected_revision=current_revision()
            ).status
            == "pending"
        )
        edited = CandidateText("Synthetic revision", "Edited fixture")
        before_edit = current_revision()
        assert (
            store.decide(
                conversation, ref, Action.EDIT, expected_revision=current_revision(), text=edited
            ).status
            == "pending"
        )
        with pytest.raises(InvalidDecision, match="changed since"):
            store.decide(conversation, ref, Action.APPROVE, expected_revision=before_edit)
        version = current_revision()
        with ThreadPoolExecutor(max_workers=2) as executor:
            attempts = [
                executor.submit(
                    store.decide, conversation, ref, Action.APPROVE, expected_revision=version
                )
                for _ in (1, 2)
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
        with psycopg.connect(url) as connection:
            pending = connection.execute(
                "INSERT INTO knowledge.candidates "
                "(id, kind, conversation_id, subject, body, confidence) "
                "VALUES (%s, 'decision', %s, 'Stale fixture', 'Synthetic', 0.9) "
                "RETURNING ref, revision",
                (stale, conversation),
            ).fetchone()
            assert pending is not None
            stale_ref, stale_revision = pending
            connection.execute(
                "INSERT INTO knowledge.candidate_sources "
                "(candidate_id, message_id, source_version_set) VALUES (%s, %s, true)",
                (stale, source),
            )
            connection.execute(
                "INSERT INTO knowledge.candidate_dependencies "
                "(candidate_id, message_id, source_version_set) VALUES (%s, %s, true)",
                (stale, source),
            )
        ingest.ingest(
            {
                "sourceUuid": sender,
                "editMessage": {
                    "targetSentTimestamp": 1760000000000,
                    "dataMessage": {
                        "timestamp": 1760000000001,
                        "message": "Synthetic edited source",
                    },
                },
            }
        )
        with pytest.raises(InvalidDecision, match="unavailable sources"):
            store.decide(conversation, stale_ref, Action.APPROVE, expected_revision=stale_revision)
        event = SourceEvent("message.erased", conversation, source)
        retractions.apply(event)
        retractions.apply(event)
        with pytest.raises(InvalidDecision, match="source has been deleted"):
            store.decide(conversation, ref, Action.UNDO, expected_revision=current_revision())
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
            connection.execute(
                "DELETE FROM knowledge.candidates WHERE id = ANY(%s)",
                ([candidate, overdue, stale],),
            )
            connection.execute(
                "DELETE FROM ingest.events WHERE conversation_id = %s", (conversation,)
            )
            connection.execute("DELETE FROM ingest.conversations WHERE id = %s", (conversation,))
