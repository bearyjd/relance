"""Ingest the whole synthetic corpus with canaries, break every service, and read what it says.

Each service runs on PostgreSQL with the structured formatter installed. Bodies, names and
numbers carry canaries, and so does every forced exception.
"""

import asyncio
import io
import json
import logging
import os
import re
import secrets
import threading
from collections.abc import Container, Iterator
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx2
import psycopg
import pytest
import uvicorn
from fastapi.testclient import TestClient
from psycopg import sql
from sqlalchemy.engine import make_url

from relance.db.fields import FieldProtector, InvalidProtectedField
from relance.db.migrate import migrate
from relance.deploy import GRANTS
from relance.extraction.queue import ExtractionQueue
from relance.extraction.reader import IngestReader
from relance.ingest.app import create_app as ingest_app
from relance.ingest.pull import IngestUnavailable, pull_once
from relance.ingest.store import IngestStore
from relance.knowledge.vault import VaultSink
from relance.logs import JsonFormatter
from relance.relay.gateway.app import GatewayTokens
from relance.relay.gateway.app import create_app as gateway_app
from relance.relay.gateway.signal import SignalAdapter
from relance.relay.highlights import Rules
from relance.relay.scheduler import Scheduler
from relance.relay.service import ZONE, Message, Relay, follow
from relance.relay.store import RelayStore
from relance.web.auth import Sessions
from relance.web.browser import SESSION
from relance.web.browser import create_app as web_app
from relance.worker import Job, Worker, build_jobs, job_app
from relance.worker import create_app as worker_app
from scripts.generate_corpus import SEED, generate

OWNER = UUID("00000000-0000-4000-8000-000000000001")
TOKEN = "synthetic-observability-token"  # noqa: S105 - fixture value
BODY, NAME, NUMBER = "Zanzibarbody", "Quillonname", "+1202555"
CANARY = f"{BODY} {NAME} {NUMBER}0177"
ROLES = ("web", "worker", "vault", "relay")
METRIC = re.compile(r'relance_[a-z_]+(\{(state|job|task)="[a-z_]+"\})? \d+(\.\d+)?')


@dataclass
class Stack:
    admin: str
    urls: dict[str, str]
    store: IngestStore
    protector: FieldProtector

    def value(self, query: str, *values: object) -> Any:
        with psycopg.connect(self.admin) as connection:
            row = connection.execute(query, values).fetchone()
        assert row is not None
        return row[0]


@pytest.fixture
def stack() -> Iterator[Stack]:
    admin_url = os.environ["DATABASE_URL"]
    suffix, password = uuid4().hex, secrets.token_hex(16)
    name = f"relance_logs_{suffix}"
    roles = {service: f"{service}_{suffix}" for service in ROLES}
    with psycopg.connect(admin_url, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        for role in roles.values():
            admin.execute(
                sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                    sql.Identifier(role), sql.Literal(password)
                )
            )
        # Thousands of one-message transactions; durability does not matter here.
        admin.execute(
            sql.SQL("ALTER DATABASE {} SET synchronous_commit = off").format(sql.Identifier(name))
        )
        url = make_url(admin_url).set(database=name)
        database = url.render_as_string(hide_password=False)
        try:
            migrate(database)
            with psycopg.connect(database) as connection:
                connection.execute(
                    "CREATE VIEW core.compose_deployment AS SELECT '{}'::jsonb AS value"
                )
                for service, role in roles.items():
                    for grant in GRANTS:
                        if f"relance_{service}" in grant:
                            connection.execute(
                                re.sub(rf"\brelance_{service}\b", role, grant).replace(
                                    "relance_ingest, ", ""
                                )
                            )
            protector = FieldProtector(secrets.token_bytes(32))
            yield Stack(
                database,
                {
                    service: url.set(username=role, password=password).render_as_string(
                        hide_password=False
                    )
                    for service, role in roles.items()
                },
                IngestStore(database, protector, OWNER),
                protector,
            )
        finally:
            admin.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(name)))
            for role in roles.values():
                admin.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(role)))


@pytest.fixture
def output() -> Iterator[io.StringIO]:
    captured = io.StringIO()
    handler = logging.StreamHandler(captured)
    handler.setFormatter(JsonFormatter("worker"))
    root, ours = logging.getLogger(), logging.getLogger("relance")
    levels = root.level, ours.level
    root.addHandler(handler)
    root.setLevel(logging.WARNING)
    ours.setLevel(logging.INFO)
    try:
        yield captured
    finally:
        root.removeHandler(handler)
        root.setLevel(levels[0])
        ours.setLevel(levels[1])


def corpus_frames(
    stack: Stack, only: Container[str] | None = None
) -> tuple[list[dict[str, Any]], set[str]]:
    """Turn every corpus message into a envelope. Enable its conversation, or `only` some."""
    people: dict[str, tuple[str, str, str]] = {}
    enabled: set[str] = set()
    frames: list[dict[str, Any]] = []
    private: set[str] = set()

    def person(label: str) -> tuple[str, str, str]:
        if label not in people:
            index = len(people)
            people[label] = (str(uuid4()), f"{NAME}{index}", f"{NUMBER}01{index:02d}")
        return people[label]

    stamp = 1760000000000
    for segment in generate(SEED):
        scope = segment["conversation_id"]
        group = segment["conversation"]["type"] == "group"
        other = next(p for p in segment["participants"] if p != "me")
        external = f"group-{scope}" if group else person(other)[0]
        if external not in enabled and (only is None or scope in only):
            enabled.add(external)
            title = f"{NAME} {scope}"
            stack.store.enable(external, "group" if group else "direct", title, knowledge=True)
        for message in segment["messages"]:
            stamp += 1
            body = f"{message['text']} {BODY}{stamp}"
            private.add(message["text"])
            data: dict[str, Any] = {"timestamp": stamp, "message": body}
            if group:
                data["groupInfo"] = {"groupId": external, "type": "DELIVER"}
            if message["from"] == "me":
                if not group:
                    data["destinationUuid"] = external
                frames.append({"sourceUuid": str(OWNER), "syncMessage": {"sentMessage": data}})
            else:
                identifier, name, number = person(message["from"])
                frames.append(
                    {
                        "sourceUuid": identifier,
                        "sourceName": name,
                        "sourceNumber": number,
                        "timestamp": stamp,
                        "dataMessage": data,
                    }
                )
    # A conversation the owner never enabled is dropped without a word.
    frames.append(
        {
            "sourceUuid": str(uuid4()),
            "sourceName": NAME,
            "sourceNumber": f"{NUMBER}0199",
            "dataMessage": {"timestamp": stamp + 1, "message": CANARY},
        }
    )
    return frames, private


async def pull(stack: Stack, payload: bytes) -> None:
    transport = httpx2.MockTransport(lambda _: httpx2.Response(200, content=payload))
    async with httpx2.AsyncClient(transport=transport, base_url="http://gateway") as client:
        await pull_once(client, stack.store, TOKEN)


def metrics(client: TestClient) -> str:
    response = client.get("/metrics")
    assert response.status_code == 200
    assert all(METRIC.fullmatch(line) for line in response.text.splitlines())
    return response.text


def raising(error: Exception) -> Any:
    def fail(*_: object, **__: object) -> Any:
        raise error

    return fail


def serve_one_failing_request(stack: Stack) -> None:
    """A real server's report of an unhandled exception in a route."""
    app = ingest_app(stack.store, TOKEN)

    @app.get("/broken")
    def broken() -> None:
        raise RuntimeError(CANARY)

    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_config=None))
    thread = threading.Thread(target=server.run)
    thread.start()
    try:

        async def request() -> int:
            async with asyncio.timeout(10):
                while not server.started:
                    await asyncio.sleep(0.02)
            port = server.servers[0].sockets[0].getsockname()[1]
            async with httpx2.AsyncClient(base_url=f"http://127.0.0.1:{port}") as client:
                return (await client.get("/broken")).status_code

        assert asyncio.run(request()) == 500
    finally:
        server.should_exit = True
        thread.join(timeout=10)


def fail_in_the_relay(stack: Stack) -> None:
    store = RelayStore(stack.urls["relay"])

    async def run() -> None:
        transport = httpx2.MockTransport(lambda _: httpx2.Response(500, text=CANARY))
        async with httpx2.AsyncClient(transport=transport, base_url="http://gateway") as client:
            now = datetime.now(UTC)
            relay = Relay(store, client, TOKEN, OWNER, dispatch=raising(RuntimeError(CANARY)))
            await relay.handle(
                {
                    "sourceUuid": str(OWNER),
                    "dataMessage": {
                        "timestamp": int(now.timestamp() * 1000),
                        "message": f"note {CANARY}",
                    },
                }
            )
            following = asyncio.create_task(follow(relay, store, client, TOKEN))
            await asyncio.sleep(0.5)
            following.cancel()
            with suppress(asyncio.CancelledError):
                await following
            scheduler = Scheduler(relay, store, Rules(ZONE), "http://localhost:8000")
            scheduler.tick = AsyncMock(side_effect=RuntimeError(CANARY))  # type: ignore[method-assign]
            running = asyncio.create_task(scheduler.run())
            await asyncio.sleep(0.05)
            await scheduler.stop(running)
            with pytest.raises(httpx2.HTTPStatusError):
                await relay.post(Message("ack", CANARY))

    asyncio.run(run())


def test_a_corpus_run_with_failures_logs_no_body_name_or_number(
    stack: Stack, output: io.StringIO, tmp_path: Path
) -> None:
    frames, private = corpus_frames(stack)
    assert len(frames) > 1500
    payload = b"".join(json.dumps(frame).encode() + b"\n" for frame in frames)
    # A record that cannot be stored, then a stream that breaks in the middle of a body.
    asyncio.run(pull(stack, payload))
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(stack.store, "ingest", raising(InvalidProtectedField(CANARY)))
        asyncio.run(pull(stack, json.dumps(frames[0]).encode() + b"\n"))
    with pytest.raises(IngestUnavailable):
        asyncio.run(pull(stack, f'{{"message": "{CANARY}"'.encode()))
    stored = stack.value("SELECT count(*) FROM ingest.messages")
    assert stored == len(frames) - 1

    # Worker: collect everything through the real read API, then fail with canaries, once
    # from Python and once from PostgreSQL, whose message quotes the value.
    async def collect() -> None:
        transport = httpx2.ASGITransport(app=ingest_app(stack.store, TOKEN))
        reader = IngestReader("http://ingest", TOKEN, transport=transport)

        async def rejected(_: datetime) -> int:
            with psycopg.connect(stack.urls["worker"]) as connection:
                connection.execute("SELECT %s::uuid", (CANARY,))
            return 0

        async def failed(_: datetime) -> int:
            raise ValueError(CANARY)

        try:
            jobs = build_jobs(stack.urls["worker"], reader, crm=True, knowledge=True, keep_days=90)
            worker = Worker(jobs)
            for job in jobs:
                while await worker.step(job) == 0:
                    pass
            broken_jobs = [Job("collect", 1, rejected), Job("wake_items", 1, failed)]
            failing = Worker(broken_jobs)
            for job in broken_jobs:
                await failing.step(job)
        finally:
            await reader.aclose()

    asyncio.run(collect())
    queue = ExtractionQueue(stack.urls["worker"])
    assert queue.pending() == stored
    with psycopg.connect(stack.admin) as connection:
        connection.execute(
            "UPDATE core.extraction_pending SET attempts = 1 WHERE conversation_id = "
            "(SELECT conversation_id FROM core.extraction_pending LIMIT 1)"
        )
    total = len(queue.backlog())

    serve_one_failing_request(stack)
    fail_in_the_relay(stack)

    # Gateway: no daemon to reach.
    tokens = GatewayTokens(*(secrets.token_hex(24) for _ in range(3)))
    gateway = TestClient(gateway_app(SignalAdapter(tmp_path / NAME, OWNER), tokens))
    gateway.get("/events/ingest", headers={"Authorization": f"Bearer {tokens.ingest}"})

    # Vault: a note titled with canaries meets a file where its folder belongs.
    root = tmp_path / "vault"
    root.mkdir()
    (root / "topics").write_text("synthetic")
    with psycopg.connect(stack.admin) as connection:
        connection.execute(
            "WITH note AS (INSERT INTO knowledge.notes (conversation_id, origin, subject, body) "
            "SELECT id, 'web', %s, %s FROM ingest.conversations LIMIT 1 RETURNING id) "
            "INSERT INTO knowledge.sink_deliveries (note_id, sink, op) "
            "SELECT id, 'vault', 'upsert' FROM note",
            (CANARY, CANARY),
        )
    sink = VaultSink(stack.urls["vault"], root)
    assert sink.deliver(now=datetime.now(UTC)) == 1

    # Web: its own role counts the queue, and an unreachable database is one line.
    sessions = Sessions.__new__(Sessions)
    sessions.active = lambda token: True  # type: ignore[method-assign]
    sessions.csrf = lambda token: "fixture-csrf"  # type: ignore[method-assign]
    discovery = AsyncMock()
    discovery.list_conversations.return_value = []
    web = web_app(
        stack.store,
        sessions,
        discovery,
        ["relance.example.test"],
        queue=ExtractionQueue(stack.urls["web"]),
    )
    with TestClient(web, base_url="https://relance.example.test") as client:
        client.cookies.set(SESSION, "fixture")
        page = client.get("/settings").text
        assert page.count("Queued · ") == total - 1 and page.count("Failed, waiting") == 1
        stack.store.configured_conversations = raising(  # type: ignore[method-assign]
            psycopg.OperationalError(CANARY)
        )
        assert client.get("/settings").status_code == 503
    del stack.store.configured_conversations

    # Metrics: every service's counts, with nothing that names anyone.
    reader = IngestReader("http://ingest", TOKEN)
    worker = TestClient(worker_app(Worker([]), queue, reader))
    exposed = "".join(
        (
            metrics(worker),
            metrics(TestClient(ingest_app(stack.store, TOKEN))),
            metrics(TestClient(job_app(Worker([]), sink.report, measure=sink.samples))),
            metrics(gateway),
        )
    )
    assert f"relance_extraction_queue_messages {stored}\n" in exposed
    assert f'relance_extraction_segments{{state="queued"}} {total - 1}\n' in exposed
    assert 'relance_extraction_segments{state="failed"} 1\n' in exposed
    assert 'relance_vault_deliveries{state="retrying"} 1\n' in exposed
    assert 'relance_signal_link{state="down"} 1\n' in exposed
    assert "relance_ingest_last_event_age_seconds " in exposed

    logged = output.getvalue()
    records = [json.loads(line) for line in logged.splitlines()]
    events = {record["event"] for record in records}
    assert {
        "acknowledgement_not_confirmed",
        "command_failed",
        "external_log",
        "highlights_scheduler_failed",
        "ingest_record_rejected",
        "self_stream_interrupted",
        "signal_stream_ended",
        "storage_unavailable",
        "vault_delivery_failed",
        "worker_job_failed",
    } <= events
    assert {"ValueError", "RuntimeError", "InvalidTextRepresentation", "OperationalError"} <= {
        record.get("error") for record in records
    }
    assert ("uvicorn.error", "RuntimeError") in {
        (record["logger"], record.get("error")) for record in records
    }
    secret_values = [BODY, NAME, NUMBER.lstrip("+"), *private]
    with psycopg.connect(stack.admin) as connection:
        secret_values += [
            str(row[0])
            for row in connection.execute(
                "SELECT external_id FROM ingest.conversations UNION "
                "SELECT value FROM ingest.identities"
            )
        ]
    for value in secret_values:
        assert value not in logged and value not in exposed


def test_the_web_role_reads_only_what_the_queue_count_needs(stack: Stack) -> None:
    assert ExtractionQueue(stack.urls["web"]).backlog() == []
    with psycopg.connect(stack.urls["web"], autocommit=True) as connection:
        for statement in (
            "SELECT message_id FROM core.extraction_pending",
            "SELECT * FROM core.extraction_pending",
            "UPDATE core.extraction_pending SET attempts = 0",
            "DELETE FROM core.extraction_pending",
        ):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                connection.execute(statement)
