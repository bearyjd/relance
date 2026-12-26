import asyncio
import os
import secrets
from collections.abc import Iterator
from uuid import UUID, uuid4

import httpx2
import psycopg
import pytest
from argon2 import PasswordHasher
from psycopg import sql
from psycopg.rows import DictRow, dict_row
from sqlalchemy.engine import make_url

from relance.crm.corrections import CorrectionStore
from relance.crm.items import Action, ItemStore
from relance.db.fields import FieldProtector
from relance.db.migrate import migrate
from relance.extraction.examples import MAX_EXAMPLE_INPUT, CorrectionExample
from relance.extraction.queue import ExtractionQueue, collect_events
from relance.extraction.reader import IngestReader
from relance.ingest.app import create_app
from relance.ingest.store import IngestStore
from relance.web.auth import InactiveSession, Sessions


@pytest.fixture
def feedback_database() -> Iterator[str]:
    original = os.environ["DATABASE_URL"]
    database = f"relance_feedback_{uuid4().hex}"
    with psycopg.connect(original, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database)))
        url = make_url(original).set(database=database).render_as_string(hide_password=False)
        try:
            migrate(url)
            yield url
        finally:
            admin.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(database)))


def test_corrections_are_encrypted_and_hidden_after_disable_or_remote_erasure(
    feedback_database: str,
) -> None:
    url = feedback_database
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
    queue = ExtractionQueue(url)
    token = secrets.token_hex(24)

    async def collect() -> int:
        transport = httpx2.ASGITransport(app=create_app(ingest, token))
        reader = IngestReader("http://ingest", token, transport=transport)
        try:
            return await collect_events(queue, reader)
        finally:
            await reader.aclose()

    def show(status: str, reason: str | None = None) -> None:
        with psycopg.connect(url) as connection:
            connection.execute(
                "UPDATE crm.items SET status = %s, dismiss_reason = %s WHERE id = %s",
                (status, reason, item),
            )

    def bind_fixture_classification(connection: psycopg.Connection[DictRow]) -> None:
        connection.execute(
            "DELETE FROM crm.item_classification_sources WHERE item_id = %s", (item,)
        )
        connection.execute(
            "INSERT INTO crm.item_classification_sources "
            "SELECT %s, id, edited_at, quote_author_key, quote_ts_ms "
            "FROM ingest.messages WHERE conversation_id = %s AND id = ANY(%s)",
            (item, conversation, [message, context]),
        )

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
            assert not corrections.record(connection, conversation, ref, "wrong", "Unverified")
            bind_fixture_classification(connection)
            assert corrections.record(connection, conversation, ref, "wrong", "Synthetic answer")
            with psycopg.connect(url) as ingest_writer:
                with pytest.raises(psycopg.errors.LockNotAvailable), ingest_writer.transaction():
                    ingest_writer.execute(
                        "SELECT id FROM ingest.conversations WHERE id = %s FOR UPDATE NOWAIT",
                        (conversation,),
                    )
            blobs = connection.execute(
                "SELECT id, key_version, input_enc, wrong_enc, right_enc "
                "FROM crm.corrections WHERE item_id = %s",
                (item,),
            ).fetchone()
            assert blobs is not None
            assert original.encode() not in blobs["input_enc"]
            assert b"question" not in blobs["wrong_enc"]
            assert (
                protector.reveal(
                    "correction_wrong",
                    blobs["id"],
                    blobs["wrong_enc"],
                    key_version=blobs["key_version"],
                )
                == "question"
            )
            assert b"Synthetic answer" not in blobs["right_enc"]
        # The example holds only while the item shows that decision.
        assert corrections.load(conversation) == []
        show("dismissed", "wrong")
        assert [row.example for row in corrections.load(conversation)] == [
            CorrectionExample(
                action="wrong",
                excerpt=original,
                previous="question",
                corrected="Synthetic answer",
            )
        ]
        show("open")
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
        with psycopg.connect(url, row_factory=dict_row) as oversize:
            oversize.execute(
                "UPDATE ingest.messages SET body_enc = %s WHERE id = %s",
                (protector.protect("message", message, "x" * (MAX_EXAMPLE_INPUT + 1)), message),
            )
            assert not corrections.record(oversize, conversation, ref, "wrong", "Long excerpt")
            oversize.rollback()
        show("dismissed", "wrong")
        assert len(corrections.load(conversation)) == 1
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
        assert ingest.disable(conversation)
        assert asyncio.run(collect()) == 1
        assert ingest.enable(sender, "direct", "Synthetic feedback") == conversation
        with psycopg.connect(url) as pruned:
            assert pruned.execute("SELECT count(*) FROM core.extraction_pending").fetchone() == (0,)
            assert pruned.execute(
                "SELECT count(*) FROM crm.corrections WHERE item_id = %s", (item,)
            ).fetchone() == (0,)
        with psycopg.connect(url, row_factory=dict_row) as rebuilt:
            rebuilt.execute("INSERT INTO crm.item_dependencies VALUES (%s, %s)", (item, context))
            assert not corrections.record(rebuilt, conversation, ref, "wrong", "Stale fixture")
            bind_fixture_classification(rebuilt)
            assert corrections.record(
                rebuilt, conversation, ref, "wrong", "Current synthetic feedback"
            )
        assert len(corrections.load(conversation)) == 1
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
        assert asyncio.run(collect()) == 1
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
