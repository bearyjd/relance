import os
import secrets
from uuid import UUID, uuid4

import psycopg
import pytest
from argon2 import PasswordHasher
from psycopg.rows import DictRow, dict_row

from relance.crm.corrections import CorrectionStore, prune_stale_corrections
from relance.crm.items import Action, ItemStore
from relance.db.fields import FieldProtector
from relance.db.migrate import migrate
from relance.extraction.examples import CorrectionExample
from relance.extraction.redactions import DerivedRedactions, SourceEvent
from relance.ingest.store import IngestStore
from relance.web.auth import InactiveSession, Sessions


def test_corrections_are_encrypted_and_hidden_after_disable_or_remote_erasure() -> None:
    url = os.environ["DATABASE_URL"]
    migrate(url)
    protector = FieldProtector(secrets.token_bytes(32))
    owner = UUID("00000000-0000-4000-8000-000000000001")
    ingest = IngestStore(url, protector, owner)
    corrections = CorrectionStore(url, protector)
    sender, foreign = str(uuid4()), str(uuid4())
    conversation = ingest.enable(sender, "direct", "Synthetic feedback")
    elsewhere = ingest.enable(foreign, "direct", "Synthetic unrelated conversation")
    item = uuid4()
    original = "Synthetic earlier text"
    message = ingest.ingest(
        {"sourceUuid": sender, "dataMessage": {"timestamp": 1760000000000, "message": original}}
    )
    context = ingest.ingest(
        {
            "sourceUuid": sender,
            "dataMessage": {"timestamp": 1760000000001, "message": "Context fixture"},
        }
    )
    assert message is not None and context is not None
    try:
        with psycopg.connect(url, row_factory=dict_row) as connection:
            row = connection.execute(
                "INSERT INTO crm.items (id, kind, channel, conversation_id, summary, confidence) "
                "VALUES (%s, 'question', 'signal', %s, 'Synthetic question', 0.9) RETURNING ref",
                (item, conversation),
            ).fetchone()
            assert row is not None
            ref = row["ref"]
            connection.execute("INSERT INTO crm.item_sources VALUES (%s, %s)", (item, message))
            connection.execute("INSERT INTO crm.item_dependencies VALUES (%s, %s)", (item, context))
            assert not corrections.record(connection, elsewhere, ref, "wrong", "Ignore")
            assert corrections.record(connection, conversation, ref, "wrong", "Synthetic answer")
            blobs = connection.execute(
                "SELECT input_enc, wrong_enc, right_enc FROM crm.corrections WHERE item_id = %s",
                (item,),
            ).fetchone()
            assert blobs is not None
            assert original.encode() not in blobs["input_enc"]
            assert b"Synthetic question" not in blobs["wrong_enc"]
            assert b"Synthetic answer" not in blobs["right_enc"]
        assert corrections.load(conversation) == [
            CorrectionExample(
                action="wrong",
                excerpt=original,
                previous="question",
                corrected="Synthetic answer",
            )
        ]
        sessions = Sessions(url, PasswordHasher().hash(secrets.token_urlsafe(20)))
        session = sessions.create()
        digest = sessions._digest(b"session", session)

        def expire_during_write(connection: psycopg.Connection[DictRow]) -> None:
            ItemStore(url).apply_owner_action(
                conversation, ref, Action.DONE, transaction=connection
            )
            assert corrections.record(connection, conversation, ref, "done", "Synthetic completion")
            connection.execute(
                "UPDATE core.web_sessions SET expires_at = clock_timestamp() - interval '1 second' "
                "WHERE token_sha256 = %s",
                (digest,),
            )

        try:
            with pytest.raises(InactiveSession):
                sessions.authorized_write(session, expire_during_write)
            with psycopg.connect(url) as verified:
                assert verified.execute(
                    "SELECT status FROM crm.items WHERE id = %s", (item,)
                ).fetchone() == ("open",)
                assert verified.execute(
                    "SELECT count(*) FROM crm.item_events WHERE item_id = %s", (item,)
                ).fetchone() == (0,)
                assert verified.execute(
                    "SELECT count(*) FROM crm.corrections WHERE item_id = %s", (item,)
                ).fetchone() == (1,)
        finally:
            with psycopg.connect(url) as verified:
                verified.execute("DELETE FROM core.web_sessions WHERE token_sha256 = %s", (digest,))
        assert corrections.load(elsewhere) == []
        assert ingest.disable(conversation)
        assert corrections.load(conversation) == []
        assert ingest.enable(sender, "direct", "Synthetic feedback") == conversation
        with psycopg.connect(url) as detached:
            detached.execute("DELETE FROM crm.item_dependencies WHERE item_id = %s", (item,))
        ingest.ingest(
            {
                "sourceUuid": sender,
                "editMessage": {
                    "targetSentTimestamp": 1760000000001,
                    "dataMessage": {
                        "timestamp": 1760000000002,
                        "message": "Updated synthetic context",
                    },
                },
            }
        )
        assert corrections.load(conversation) == []
        with psycopg.connect(url) as pruned:
            prune_stale_corrections(pruned, conversation, context)
            assert pruned.execute(
                "SELECT count(*) FROM crm.corrections WHERE item_id = %s", (item,)
            ).fetchone() == (0,)
        with psycopg.connect(url, row_factory=dict_row) as rebuilt:
            rebuilt.execute("INSERT INTO crm.item_dependencies VALUES (%s, %s)", (item, context))
            assert corrections.record(
                rebuilt, conversation, ref, "wrong", "Current synthetic feedback"
            )
        ingest.ingest(
            {
                "sourceUuid": sender,
                "dataMessage": {
                    "timestamp": 1760000000003,
                    "remoteDelete": {"timestamp": 1760000000003, "targetTimestamp": 1760000000001},
                },
            }
        )
        assert corrections.load(conversation) == []
        with psycopg.connect(url, row_factory=dict_row) as connection:
            assert not corrections.record(
                connection, conversation, ref, "done", "Synthetic completion"
            )
        with psycopg.connect(url) as detached:
            detached.execute("DELETE FROM crm.item_dependencies WHERE item_id = %s", (item,))
        DerivedRedactions(url).apply(SourceEvent("message.erased", conversation, context))
        with psycopg.connect(url) as redacted:
            assert redacted.execute(
                "SELECT count(*) FROM crm.corrections WHERE item_id = %s", (item,)
            ).fetchone() == (0,)
    finally:
        with psycopg.connect(url) as verified:
            verified.execute("DELETE FROM crm.items WHERE id = %s", (item,))
            verified.execute(
                "DELETE FROM ingest.events WHERE conversation_id = ANY(%s)",
                ([conversation, elsewhere],),
            )
            verified.execute(
                "DELETE FROM ingest.conversations WHERE id = ANY(%s)", ([conversation, elsewhere],)
            )
