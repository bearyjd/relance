import asyncio
import os
import secrets
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from queue import Queue
from time import monotonic, sleep
from uuid import UUID, uuid4

import httpx2
import psycopg
import pytest
from alembic import command
from alembic.config import Config
from psycopg import sql
from psycopg.rows import DictRow, dict_row
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url

from relance.db.fields import FieldProtector
from relance.db.migrate import migrate
from relance.extraction.leases import Leases
from relance.extraction.queue import ExtractionQueue, IngestEvent, collect_events
from relance.extraction.reader import IngestReader
from relance.ingest.app import create_app
from relance.ingest.store import IngestStore, append_event

NOW = datetime(2026, 2, 3, tzinfo=UTC)


@pytest.fixture
def empty_database() -> Iterator[str]:
    admin_url = os.environ["DATABASE_URL"]
    name = f"relance_queue_{uuid4().hex}"
    with psycopg.connect(admin_url, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        url = make_url(admin_url).set(database=name).render_as_string(hide_password=False)
        try:
            yield url
        finally:
            admin.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(name)))


@pytest.fixture
def database_url(empty_database: str) -> str:
    migrate(empty_database)
    return empty_database


def test_page_is_atomic_and_erasure_removes_pending_work(database_url: str) -> None:
    queue = ExtractionQueue(database_url)
    conversation, message, item = uuid4(), uuid4(), uuid4()
    after = queue.cursor()
    created = IngestEvent(after + 2, "message.created", conversation, message, NOW)
    edited = IngestEvent(after + 3, "message.edited", conversation, message, NOW)
    erased = IngestEvent(after + 4, "message.erased", conversation, message, NOW)
    malformed = IngestEvent(after + 5, "message.edited", conversation, None, NOW)
    wrong_scope = IngestEvent(after + 4, "message.erased", uuid4(), message, NOW)
    with psycopg.connect(database_url) as connection:
        connection.execute(
            "INSERT INTO crm.items (id, kind, channel, conversation_id, summary, confidence) "
            "VALUES (%s, 'ask', 'signal', %s, 'Synthetic reminder', 0.9)",
            (item, conversation),
        )
        connection.execute("INSERT INTO crm.item_sources VALUES (%s, %s)", (item, message))

    assert queue.consume(after, [created, edited])
    assert queue.cursor() == edited.seq
    assert not queue.consume(after, [created, edited])
    with pytest.raises(ValueError, match="changed conversation scope"):
        queue.consume(edited.seq, [wrong_scope])
    with pytest.raises(ValueError, match="require conversation and message IDs"):
        queue.consume(edited.seq, [erased, malformed])
    assert queue.cursor() == edited.seq
    with psycopg.connect(database_url) as connection:
        assert connection.execute(
            "SELECT event_seq FROM core.extraction_pending WHERE message_id = %s", (message,)
        ).fetchone() == (edited.seq,)
        assert connection.execute(
            "SELECT source_redacted FROM crm.items WHERE id = %s", (item,)
        ).fetchone() == (False,)

    ignored = IngestEvent(after + 8, "message.reacted", None, None, NOW)
    assert queue.consume(edited.seq, [erased, ignored])
    assert queue.cursor() == ignored.seq
    with psycopg.connect(database_url) as connection:
        assert (
            connection.execute(
                "SELECT event_seq FROM core.extraction_pending WHERE message_id = %s", (message,)
            ).fetchone()
            is None
        )
        assert connection.execute(
            "SELECT source_redacted FROM crm.items WHERE id = %s", (item,)
        ).fetchone() == (True,)


def test_collector_reads_only_the_authenticated_ingest_event_feed(database_url: str) -> None:
    queue = ExtractionQueue(database_url)
    owner = UUID("00000000-0000-4000-8000-000000000001")
    store = IngestStore(database_url, FieldProtector(secrets.token_bytes(32)), owner)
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
    app = httpx2.ASGITransport(app=create_app(store, token))

    async def respond(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == "/v1/events"
        assert request.method == "GET" and request.headers["Authorization"] == f"Bearer {token}"
        return await app.handle_async_request(request)

    async def run() -> None:
        reader = IngestReader("http://ingest", token, transport=httpx2.MockTransport(respond))
        try:
            assert await collect_events(queue, reader) == 1
            assert await collect_events(queue, reader) == 0
        finally:
            await reader.aclose()
            await app.aclose()

    asyncio.run(run())
    with psycopg.connect(database_url) as connection:
        assert connection.execute(
            "SELECT message_id, conversation_id, event_seq "
            "FROM core.extraction_pending WHERE message_id = %s",
            (message,),
        ).fetchone() == (message, conversation, queue.cursor())


def test_ingest_event_sequences_do_not_skip_uncommitted_erasures(database_url: str) -> None:
    owner = UUID("00000000-0000-4000-8000-000000000001")
    store = IngestStore(database_url, FieldProtector(secrets.token_bytes(32)), owner)
    first = store.enable(str(uuid4()), "direct", "Synthetic first conversation")
    second = store.enable(str(uuid4()), "direct", "Synthetic second conversation")
    published_pid: Queue[int] = Queue()
    erased, newer = uuid4(), uuid4()

    def append_next() -> None:
        with psycopg.connect(database_url, row_factory=dict_row) as connection:
            published_pid.put(connection.info.backend_pid)
            append_event(connection, "message.created", second, newer)

    with ThreadPoolExecutor(max_workers=1) as executor:
        with psycopg.connect(database_url, row_factory=dict_row) as connection:
            append_event(connection, "message.erased", first, erased)
            next_event = executor.submit(append_next)
            publisher = published_pid.get(timeout=3)
            deadline = monotonic() + 3
            with psycopg.connect(database_url, autocommit=True) as monitor:
                while monotonic() < deadline:
                    row = monitor.execute(
                        "SELECT wait_event FROM pg_stat_activity WHERE pid = %s", (publisher,)
                    ).fetchone()
                    if row is not None and row[0] == "advisory":
                        break
                    if next_event.done():
                        pytest.fail("Publisher allocated an event before the first one committed")
                    sleep(0.02)
                else:
                    pytest.fail("Second publisher did not wait for the first transaction")
            assert store.events(0, 100) == []
        next_event.result(timeout=3)

    assert [row["message_id"] for row in store.events(0, 100)] == [erased, newer]


def test_first_collection_replays_a_populated_upgrade_from_0005(empty_database: str) -> None:
    engine = create_engine(make_url(empty_database).set(drivername="postgresql+psycopg"))
    config = Config()
    root = Path(__file__).resolve().parents[2]
    config.set_main_option("script_location", str(root / "relance/db/migrations"))
    try:
        with engine.begin() as connection:
            config.attributes["connection"] = connection
            command.upgrade(config, "0005")
    finally:
        engine.dispose()
    owner = UUID("00000000-0000-4000-8000-000000000001")
    ingest = IngestStore(empty_database, FieldProtector(secrets.token_bytes(32)), owner)
    sender = str(uuid4())
    conversation = ingest.enable(sender, "direct", "Synthetic existing conversation")
    sent = 1760000000000
    removed = ingest.ingest(
        {"sourceUuid": sender, "dataMessage": {"timestamp": sent, "message": "Old fixture"}}
    )
    surviving = ingest.ingest(
        {"sourceUuid": sender, "dataMessage": {"timestamp": sent + 1, "message": "Current fixture"}}
    )
    assert removed is not None and surviving is not None
    item = uuid4()
    with psycopg.connect(empty_database) as connection:
        connection.execute(
            "INSERT INTO crm.items (id, kind, channel, conversation_id, summary, confidence) "
            "VALUES (%s, 'ask', 'signal', %s, 'Old synthetic reminder', 0.9)",
            (item, conversation),
        )
        connection.execute("INSERT INTO crm.item_sources VALUES (%s, %s)", (item, removed))
    ingest.ingest(
        {
            "sourceUuid": sender,
            "dataMessage": {
                "timestamp": sent + 2,
                "remoteDelete": {"targetTimestamp": sent, "timestamp": sent + 2},
            },
        }
    )
    migrate(empty_database)
    queue = ExtractionQueue(empty_database)
    rows = ingest.events(0, 100)
    page = [
        IngestEvent(
            row["seq"], row["type"], row["conversation_id"], row["message_id"], row["created_at"]
        )
        for row in rows
    ]
    assert queue.consume(0, page)
    assert queue.cursor() == page[-1].seq
    with psycopg.connect(empty_database) as connection:
        assert connection.execute("SELECT message_id FROM core.extraction_pending").fetchall() == [
            (surviving,)
        ]
        assert connection.execute(
            "SELECT source_redacted FROM crm.items WHERE id = %s", (item,)
        ).fetchone() == (True,)


def test_lease_retries_and_settlement_are_atomic_and_scoped(database_url: str) -> None:
    queue = ExtractionQueue(database_url)
    leases = Leases(database_url)
    owner = UUID("00000000-0000-4000-8000-000000000001")
    store = IngestStore(database_url, FieldProtector(secrets.token_bytes(32)), owner)
    sender = str(uuid4())
    conversation = store.enable(sender, "direct", "Synthetic scheduled work")
    message = store.ingest(
        {
            "sourceUuid": sender,
            "dataMessage": {"timestamp": 1760000000000, "message": "Synthetic work"},
        }
    )
    assert message is not None
    assert queue.consume(0, [IngestEvent(1, "message.created", conversation, message, NOW)])
    first = leases.claim(conversation)
    assert first is not None and first.jobs[0].message_id == message
    assert leases.claim(conversation) is None
    assert leases.defer(first)
    assert leases.claim(conversation) is None

    with psycopg.connect(database_url) as connection:
        assert connection.execute(
            "SELECT attempts FROM core.extraction_pending WHERE message_id = %s", (message,)
        ).fetchone() == (1,)
        connection.execute(
            "UPDATE core.extraction_pending SET ready_at = now() WHERE message_id = %s", (message,)
        )
    claimed = leases.claim(conversation)
    assert claimed is not None and claimed.id != first.id
    assert not leases.settle(first, lambda _: pytest.fail("An old lease reached the writer"))
    assert queue.consume(1, [IngestEvent(2, "message.edited", conversation, message, NOW)])
    assert not leases.settle(claimed, lambda _: pytest.fail("A stale source reached the writer"))

    fresh = leases.claim(conversation)
    assert fresh is not None and fresh.jobs[0].event_seq == 2
    marker = uuid4()

    def persist(connection: psycopg.Connection[DictRow]) -> None:
        connection.execute(
            "INSERT INTO crm.items (id, kind, channel, conversation_id, summary, confidence) "
            "VALUES (%s, 'ask', 'signal', %s, 'Synthetic settled item', 0.9)",
            (marker, conversation),
        )

    def fail(connection: psycopg.Connection[DictRow]) -> None:
        persist(connection)
        raise RuntimeError("Synthetic callback failure")

    with pytest.raises(RuntimeError, match="callback failure"):
        leases.settle(fresh, fail)
    with psycopg.connect(database_url) as connection:
        assert (
            connection.execute("SELECT 1 FROM crm.items WHERE id = %s", (marker,)).fetchone()
            is None
        )
    assert leases.settle(fresh, persist)
    assert leases.claim(conversation) is None
