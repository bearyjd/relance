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
from psycopg.rows import dict_row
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


def migrate_to(url: str, revision: str) -> None:
    engine = create_engine(make_url(url).set(drivername="postgresql+psycopg"))
    config = Config()
    root = Path(__file__).resolve().parents[2]
    config.set_main_option("script_location", str(root / "relance/db/migrations"))
    try:
        with engine.begin() as connection:
            config.attributes["connection"] = connection
            command.upgrade(config, revision)
    finally:
        engine.dispose()


def test_first_collection_replays_a_populated_upgrade_from_0005(empty_database: str) -> None:
    migrate_to(empty_database, "0005")
    owner = UUID("00000000-0000-4000-8000-000000000001")
    ingest = IngestStore(empty_database, FieldProtector(secrets.token_bytes(32)), owner)
    sender = str(uuid4())
    # Written as that schema stored them: the current writers need a newer one.
    conversation, removed, surviving = uuid4(), uuid4(), uuid4()
    with psycopg.connect(empty_database, row_factory=dict_row) as connection:
        connection.execute(
            "INSERT INTO ingest.conversations (id, channel, external_id, type, title, enabled, "
            "enabled_at) VALUES (%s, 'signal', %s, 'direct', 'Synthetic', true, now())",
            (conversation, sender),
        )
        for stamp, message in enumerate((removed, surviving), start=1760000000000):
            connection.execute(
                "INSERT INTO ingest.messages (id, conversation_id, channel, from_me, author_key, "
                "sent_ts_ms, sent_at, kind, body_enc, writer_revision) "
                "VALUES (%s, %s, 'signal', true, 'me', %s, %s, 'text', 'fixture', 4)",
                (message, conversation, stamp, NOW),
            )
            append_event(connection, "message.created", conversation, message)
    item = uuid4()
    with psycopg.connect(empty_database) as connection:
        connection.execute(
            "INSERT INTO crm.items (id, kind, channel, conversation_id, summary, confidence) "
            "VALUES (%s, 'ask', 'signal', %s, 'Old synthetic reminder', 0.9)",
            (item, conversation),
        )
        connection.execute("INSERT INTO crm.item_sources VALUES (%s, %s)", (item, removed))
    with psycopg.connect(empty_database, row_factory=dict_row) as connection:
        connection.execute(
            "UPDATE ingest.messages SET body_enc = NULL, erased_at = now(), "
            "erased_reason = 'remote' WHERE id = %s",
            (removed,),
        )
        append_event(connection, "message.erased", conversation, removed)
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


def test_lease_retries_and_release_preserve_pending_work(database_url: str) -> None:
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
    assert not leases.release(first)
    assert queue.consume(1, [IngestEvent(2, "message.edited", conversation, message, NOW)])
    assert not leases.defer(claimed)

    fresh = leases.claim(conversation)
    assert fresh is not None and fresh.jobs[0].event_seq == 2
    assert leases.release(fresh)
    again = leases.claim(conversation)
    assert again is not None and again.id != fresh.id and again.jobs == fresh.jobs


def test_edit_invalidates_the_whole_batch_and_quote_cleanup_has_its_own_clock(
    database_url: str,
) -> None:
    queue = ExtractionQueue(database_url)
    leases = Leases(database_url)
    owner = UUID("00000000-0000-4000-8000-000000000001")
    store = IngestStore(database_url, FieldProtector(secrets.token_bytes(32)), owner)
    first_scope = store.enable(str(uuid4()), "direct", "Synthetic batch")
    first, second = uuid4(), uuid4()
    assert queue.consume(
        0,
        [
            IngestEvent(1, "message.created", first_scope, first, NOW),
            IngestEvent(2, "message.created", first_scope, second, NOW),
        ],
    )
    replaced = leases.claim(first_scope)
    assert replaced is not None and len(replaced.jobs) == 2
    assert queue.consume(2, [IngestEvent(3, "message.edited", first_scope, first, NOW)])
    assert not leases.release(replaced)
    refreshed = leases.claim(first_scope)
    assert refreshed is not None and len(refreshed.jobs) == 2

    second_sender = str(uuid4())
    second_scope = store.enable(second_sender, "direct", "Synthetic quote refresh")
    fresh, quote = uuid4(), uuid4()
    assert queue.consume(
        3,
        [
            IngestEvent(4, "message.created", second_scope, fresh, datetime.now(UTC)),
            IngestEvent(5, "message.quote_erased", second_scope, quote, NOW),
        ],
    )
    earliest = leases.claim(second_scope)
    assert earliest is not None and [job.message_id for job in earliest.jobs] == [quote]
    assert store.disable(second_scope)
    assert leases.claim(second_scope) is None
    assert store.enable(second_sender, "direct", "Synthetic quote refresh") == second_scope
    assert not leases.defer(earliest)
    replacement = leases.claim(second_scope)
    assert replacement is not None and replacement.id != earliest.id


def test_lease_upgrade_preserves_queued_retry_state(empty_database: str) -> None:
    migrate_to(empty_database, "0006")
    message_id, conversation = uuid4(), uuid4()
    future = datetime(2030, 2, 3, tzinfo=UTC)
    with psycopg.connect(empty_database) as connection:
        connection.execute(
            "INSERT INTO core.extraction_pending "
            "(message_id, conversation_id, event_seq, last_activity_at, ready_at, attempts) "
            "VALUES (%s, %s, 1, %s, %s, 3)",
            (message_id, conversation, NOW, future),
        )
    migrate(empty_database)
    with psycopg.connect(empty_database) as connection:
        assert connection.execute(
            "SELECT last_activity_at, ready_at, attempts, lease_id, lease_until "
            "FROM core.extraction_pending WHERE message_id = %s AND conversation_id = %s",
            (message_id, conversation),
        ).fetchone() == (NOW, future, 3, None, None)


def test_candidate_migration_reconciles_a_previously_redacted_note(empty_database: str) -> None:
    migrate_to(empty_database, "0006")
    candidate, conversation, note = uuid4(), uuid4(), uuid4()
    with psycopg.connect(empty_database) as connection:
        connection.execute(
            "INSERT INTO knowledge.candidates "
            "(id, kind, conversation_id, subject, body, confidence, status) "
            "VALUES (%s, 'decision', %s, 'Source deleted', '', 0.9, 'retracted')",
            (candidate, conversation),
        )
        connection.execute(
            "INSERT INTO knowledge.notes "
            "(id, candidate_id, conversation_id, origin, subject, body, source_redacted) "
            "VALUES (%s, %s, %s, 'candidate', 'Source deleted', '', true)",
            (note, candidate, conversation),
        )
        connection.execute(
            "INSERT INTO knowledge.sink_deliveries (note_id, sink, op, status, target_ref) "
            "VALUES (%s, 'vault', 'upsert', 'done', 'synthetic-vault-id'), "
            "(%s, 'vault', 'upsert', 'done', 'synthetic-other-id'), "
            "(%s, 'vault', 'upsert', 'pending', NULL)",
            (note, note, note),
        )
    migrate(empty_database)
    migrate(empty_database)
    with psycopg.connect(empty_database) as connection:
        assert connection.execute(
            "SELECT source_redacted FROM knowledge.candidates WHERE id = %s", (candidate,)
        ).fetchone() == (True,)
        entries = connection.execute(
            "SELECT op, status, target_ref FROM knowledge.sink_deliveries WHERE note_id = %s",
            (note,),
        ).fetchall()
        assert set(entries) == {
            ("upsert", "done", "synthetic-vault-id"),
            ("upsert", "done", "synthetic-other-id"),
            ("retract", "pending", "synthetic-vault-id"),
            ("retract", "pending", "synthetic-other-id"),
            ("retract", "pending", None),
        }
