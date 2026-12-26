import os
import secrets
from uuid import UUID, uuid4

import psycopg
import pytest

from relance.db.fields import FieldProtector
from relance.db.migrate import migrate
from relance.extraction.redactions import REDACTED, DerivedRedactions, SourceEvent
from relance.ingest.store import IngestStore

OWNER = UUID("00000000-0000-4000-8000-000000000001")
START = 1_760_000_000_000
CANARY = "synthetic source phrase to remove"


def seed_derivatives(url: str, conversation: UUID, message: UUID) -> tuple[UUID, UUID, UUID]:
    item, candidate, note = uuid4(), uuid4(), uuid4()
    with psycopg.connect(url) as connection:
        connection.execute(
            "INSERT INTO crm.items "
            "(id, kind, channel, conversation_id, summary, due_at, due_hint, confidence) "
            "VALUES (%s, 'ask', 'signal', %s, %s, now(), %s, 0.9)",
            (item, conversation, CANARY, CANARY),
        )
        connection.execute("INSERT INTO crm.item_sources VALUES (%s, %s)", (item, message))
        connection.execute(
            "INSERT INTO crm.corrections (action, item_id, conversation_id, source_message_ids, "
            "input_enc, wrong_enc, right_enc) VALUES ('wrong', %s, %s, %s, %s, %s, %s)",
            (
                item,
                conversation,
                [message],
                b"synthetic-input",
                b"synthetic-wrong",
                b"synthetic-right",
            ),
        )
        connection.execute(
            "INSERT INTO knowledge.candidates "
            "(id, kind, conversation_id, subject, body, confidence, status) "
            "VALUES (%s, 'decision', %s, %s, %s, 0.9, 'approved')",
            (candidate, conversation, CANARY, CANARY),
        )
        connection.execute(
            "INSERT INTO knowledge.candidate_sources VALUES (%s, %s)", (candidate, message)
        )
        connection.execute(
            "INSERT INTO knowledge.notes "
            "(id, candidate_id, conversation_id, origin, subject, body) "
            "VALUES (%s, %s, %s, 'candidate', %s, %s)",
            (note, candidate, conversation, CANARY, CANARY),
        )
    return item, candidate, note


def test_remote_erasure_redacts_only_matching_derivatives_and_is_idempotent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    url = os.environ["DATABASE_URL"]
    migrate(url)
    ingest = IngestStore(url, FieldProtector(secrets.token_bytes(32)), OWNER)
    sender = str(uuid4())
    conversation = ingest.enable(sender, "direct", "Synthetic conversation", knowledge=True)
    message = ingest.ingest(
        {"sourceUuid": sender, "dataMessage": {"timestamp": START, "message": CANARY}}
    )
    assert message is not None
    item, candidate, note = seed_derivatives(url, conversation, message)
    other = uuid4()
    other_item, other_candidate, other_note = seed_derivatives(url, other, message)
    mismatched_correction = uuid4()
    with psycopg.connect(url) as connection:
        with pytest.raises(psycopg.errors.ForeignKeyViolation), connection.transaction():
            connection.execute(
                "INSERT INTO knowledge.notes "
                "(candidate_id, conversation_id, origin, subject, body) "
                "VALUES (%s, %s, 'candidate', %s, %s)",
                (candidate, other, CANARY, CANARY),
            )
        connection.execute(
            "INSERT INTO crm.corrections "
            "(id, action, item_id, conversation_id, source_message_ids, "
            "input_enc, wrong_enc, right_enc) VALUES (%s, 'wrong', %s, %s, %s, %s, %s, %s)",
            (
                mismatched_correction,
                other_item,
                conversation,
                [uuid4()],
                b"fixture",
                b"fixture",
                b"fixture",
            ),
        )
    store = DerivedRedactions(url)

    try:
        store.apply(SourceEvent("message.created", conversation, message))
        with pytest.raises(ValueError):
            store.apply(SourceEvent("message.erased", conversation, None))
        with psycopg.connect(url) as connection:
            connection.execute(
                "UPDATE ingest.conversations SET enabled = false WHERE id = %s", (conversation,)
            )
        ingest.ingest(
            {
                "sourceUuid": sender,
                "dataMessage": {
                    "timestamp": START + 1,
                    "remoteDelete": {"targetTimestamp": START, "timestamp": START + 1},
                },
            }
        )
        events = [event for event in ingest.events(0, 1000) if event["message_id"] == message]
        assert [event["type"] for event in events] == ["message.erased"]
        source = SourceEvent(
            events[0]["type"], events[0]["conversation_id"], events[0]["message_id"]
        )

        def fail_knowledge(*_: object) -> None:
            raise RuntimeError("synthetic knowledge write failure")

        with monkeypatch.context() as scoped:
            scoped.setattr(DerivedRedactions, "_redact_knowledge", staticmethod(fail_knowledge))
            with pytest.raises(RuntimeError, match="synthetic knowledge write failure"):
                store.apply(source)
        with psycopg.connect(url) as connection:
            assert connection.execute(
                "SELECT summary, source_redacted FROM crm.items WHERE id = %s", (item,)
            ).fetchone() == (CANARY, False)

        store.apply(source)
        store.apply(source)
        with psycopg.connect(url) as connection:
            assert connection.execute(
                "SELECT summary, due_at, due_hint, source_redacted, status "
                "FROM crm.items WHERE id = %s",
                (item,),
            ).fetchone() == (REDACTED, None, None, True, "open")
            assert connection.execute(
                "SELECT summary FROM crm.items WHERE id = %s", (other_item,)
            ).fetchone() == (CANARY,)
            assert connection.execute(
                "SELECT count(*) FROM crm.item_events WHERE item_id = %s", (item,)
            ).fetchone() == (1,)
            assert connection.execute(
                "SELECT count(*) FROM crm.corrections WHERE item_id = %s", (item,)
            ).fetchone() == (0,)
            assert connection.execute(
                "SELECT count(*) FROM crm.corrections WHERE conversation_id = %s AND item_id = %s",
                (other, other_item),
            ).fetchone() == (1,)
            assert connection.execute(
                "SELECT status, subject, body FROM knowledge.candidates WHERE id = %s", (candidate,)
            ).fetchone() == ("retracted", REDACTED, "")
            assert connection.execute(
                "SELECT status, subject FROM knowledge.candidates WHERE id = %s", (other_candidate,)
            ).fetchone() == ("approved", CANARY)
            assert connection.execute(
                "SELECT subject, body, source_redacted FROM knowledge.notes WHERE id = %s", (note,)
            ).fetchone() == (REDACTED, "", True)
            assert connection.execute(
                "SELECT subject FROM knowledge.notes WHERE id = %s", (other_note,)
            ).fetchone() == (CANARY,)
            assert connection.execute(
                "SELECT count(*) FROM crm.corrections WHERE id = %s", (mismatched_correction,)
            ).fetchone() == (1,)
            assert connection.execute(
                "SELECT from_status, to_status FROM knowledge.candidate_events "
                "WHERE candidate_id = %s",
                (candidate,),
            ).fetchall() == [("approved", "retracted")]
    finally:
        with psycopg.connect(url) as connection:
            connection.execute("DELETE FROM crm.items WHERE id = ANY(%s)", ([item, other_item],))
            connection.execute(
                "DELETE FROM knowledge.candidates WHERE id = ANY(%s)",
                ([candidate, other_candidate],),
            )
            connection.execute(
                "DELETE FROM ingest.events WHERE conversation_id = %s", (conversation,)
            )
            connection.execute("DELETE FROM ingest.conversations WHERE id = %s", (conversation,))


def test_uncited_model_input_redacts_derived_text_in_its_own_scope() -> None:
    url = os.environ["DATABASE_URL"]
    migrate(url)
    scope, other_scope, cited, uncited = uuid4(), uuid4(), uuid4(), uuid4()
    tracked, candidate, note = seed_derivatives(url, scope, cited)
    other_item, other_candidate, other_note = seed_derivatives(url, other_scope, cited)
    with psycopg.connect(url) as connection:
        for item, knowledge in [(tracked, candidate), (other_item, other_candidate)]:
            connection.execute("INSERT INTO crm.item_dependencies VALUES (%s, %s)", (item, uncited))
            connection.execute(
                "INSERT INTO knowledge.candidate_dependencies VALUES (%s, %s)", (knowledge, uncited)
            )
    try:
        redactions = DerivedRedactions(url)
        redactions.apply(SourceEvent("message.erased", scope, uncited))
        redactions.apply(SourceEvent("message.erased", scope, uncited))
        with psycopg.connect(url) as connection:
            assert connection.execute(
                "SELECT summary FROM crm.items WHERE id = %s", (tracked,)
            ).fetchone() == (REDACTED,)
            assert connection.execute(
                "SELECT summary FROM crm.items WHERE id = %s", (other_item,)
            ).fetchone() == (CANARY,)
            assert connection.execute(
                "SELECT body FROM knowledge.notes WHERE id = %s", (note,)
            ).fetchone() == ("",)
            assert connection.execute(
                "SELECT body FROM knowledge.notes WHERE id = %s", (other_note,)
            ).fetchone() == (CANARY,)
            assert connection.execute(
                "SELECT status FROM knowledge.candidates WHERE id = %s", (candidate,)
            ).fetchone() == ("retracted",)
            assert connection.execute(
                "SELECT count(*) FROM crm.corrections WHERE item_id = %s", (tracked,)
            ).fetchone() == (0,)
            assert connection.execute(
                "SELECT count(*) FROM crm.item_sources WHERE item_id = %s AND message_id = %s",
                (tracked, uncited),
            ).fetchone() == (0,)
    finally:
        with psycopg.connect(url) as connection:
            connection.execute("DELETE FROM crm.items WHERE id = ANY(%s)", ([tracked, other_item],))
            connection.execute(
                "DELETE FROM knowledge.candidates WHERE id = ANY(%s)",
                ([candidate, other_candidate],),
            )
