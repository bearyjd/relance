import asyncio
import os
import secrets
from uuid import UUID, uuid4

import httpx2
import psycopg
import pytest

from relance.db.fields import FieldProtector
from relance.db.migrate import migrate
from relance.extraction.queue import ExtractionQueue, IngestEvent, collect_events
from relance.extraction.reader import IngestReader
from relance.ingest.app import create_app
from relance.ingest.store import IngestStore


def test_page_is_atomic_and_remote_erasure_prevents_requeue() -> None:
    url = os.environ["DATABASE_URL"]
    migrate(url)
    queue = ExtractionQueue(url)
    conversation, message, item = uuid4(), uuid4(), uuid4()
    after = queue.cursor()
    created = IngestEvent(after + 2, "message.created", conversation, message)
    edited = IngestEvent(after + 3, "message.edited", conversation, message)
    erased = IngestEvent(after + 4, "message.erased", conversation, message)
    malformed = IngestEvent(after + 5, "message.edited", conversation, None)
    with psycopg.connect(url) as connection:
        connection.execute(
            "INSERT INTO crm.items (id, kind, channel, conversation_id, summary, confidence) "
            "VALUES (%s, 'ask', 'signal', %s, 'Synthetic reminder', 0.9)",
            (item, conversation),
        )
        connection.execute("INSERT INTO crm.item_sources VALUES (%s, %s)", (item, message))

    try:
        assert queue.consume(after, [created, edited])
        assert queue.cursor() == edited.seq
        assert not queue.consume(after, [created, edited])

        with pytest.raises(ValueError, match="require conversation and message IDs"):
            queue.consume(edited.seq, [erased, malformed])
        assert queue.cursor() == edited.seq
        with psycopg.connect(url) as connection:
            assert connection.execute(
                "SELECT event_seq FROM core.extraction_pending WHERE message_id = %s", (message,)
            ).fetchone() == (edited.seq,)
            assert connection.execute(
                "SELECT source_redacted FROM crm.items WHERE id = %s", (item,)
            ).fetchone() == (False,)

        late_edit = IngestEvent(after + 7, "message.edited", conversation, message)
        ignored = IngestEvent(after + 8, "message.reacted", None, None)
        assert queue.consume(edited.seq, [erased, late_edit, ignored])
        assert queue.cursor() == ignored.seq
        with psycopg.connect(url) as connection:
            assert connection.execute(
                "SELECT event_seq FROM core.extraction_erased WHERE message_id = %s", (message,)
            ).fetchone() == (erased.seq,)
            assert (
                connection.execute(
                    "SELECT event_seq FROM core.extraction_pending WHERE message_id = %s",
                    (message,),
                ).fetchone()
                is None
            )
            assert connection.execute(
                "SELECT source_redacted FROM crm.items WHERE id = %s", (item,)
            ).fetchone() == (True,)
    finally:
        with psycopg.connect(url) as connection:
            connection.execute("DELETE FROM crm.items WHERE id = %s", (item,))
            connection.execute(
                "DELETE FROM core.extraction_pending WHERE message_id = %s", (message,)
            )
            connection.execute(
                "DELETE FROM core.extraction_erased WHERE message_id = %s", (message,)
            )
            connection.execute("UPDATE core.extraction_cursor SET seq = %s", (after,))


def test_collector_reads_the_real_ingest_route_without_fetching_bodies() -> None:
    url = os.environ["DATABASE_URL"]
    migrate(url)
    queue = ExtractionQueue(url)
    after = queue.cursor()
    with psycopg.connect(url) as connection:
        connection.execute(
            "UPDATE core.extraction_cursor SET seq = "
            "GREATEST(seq, (SELECT COALESCE(max(seq), 0) FROM ingest.events))"
        )
    owner = UUID("00000000-0000-4000-8000-000000000001")
    store = IngestStore(url, FieldProtector(secrets.token_bytes(32)), owner)
    sender = str(uuid4())
    conversation = store.enable(sender, "direct", "Synthetic work")
    message = store.ingest(
        {
            "sourceUuid": sender,
            "dataMessage": {"timestamp": 1760000000000, "message": "Synthetic work"},
        }
    )
    assert message is not None
    token = secrets.token_hex(24)

    async def run() -> None:
        transport = httpx2.ASGITransport(app=create_app(store, token))
        reader = IngestReader("http://ingest", token, transport=transport)
        try:
            assert await collect_events(queue, reader) == 1
            assert await collect_events(queue, reader) == 0
        finally:
            await reader.aclose()

    try:
        asyncio.run(run())
        with psycopg.connect(url) as connection:
            assert connection.execute(
                "SELECT message_id, conversation_id, event_seq "
                "FROM core.extraction_pending WHERE message_id = %s",
                (message,),
            ).fetchone() == (message, conversation, queue.cursor())
    finally:
        with psycopg.connect(url) as connection:
            connection.execute(
                "DELETE FROM core.extraction_pending WHERE message_id = %s", (message,)
            )
            connection.execute("UPDATE core.extraction_cursor SET seq = %s", (after,))
            connection.execute(
                "DELETE FROM ingest.events WHERE conversation_id = %s", (conversation,)
            )
            connection.execute("DELETE FROM ingest.conversations WHERE id = %s", (conversation,))
