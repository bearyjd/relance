"""Run the relay against PostgreSQL, the gateway and the simulated Signal account."""

import asyncio
import os
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from secrets import token_hex
from typing import Any
from uuid import UUID, uuid4

import httpx2
import psycopg
import pytest
import uvicorn
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from psycopg import sql
from psycopg.conninfo import make_conninfo

from relance.db.fields import FieldProtector
from relance.db.migrate import migrate
from relance.deploy import GRANTS
from relance.ingest.pull import pull_once
from relance.ingest.store import IngestStore
from relance.relay.commands import Command, Verb
from relance.relay.gateway.app import GatewayTokens, create_app
from relance.relay.gateway.signal import SignalAdapter
from relance.relay.service import Message, Relay, follow
from relance.relay.store import Ref, RelayStore

SERVER = Path(__file__).resolve().parents[2] / "tools" / "fake-signal" / "server.py"
OWNER = UUID("00000000-0000-4000-8000-000000000001")
CONTACT = "00000000-0000-4000-8000-000000000002"
START = 1760000000000
NOW = datetime.fromtimestamp(START / 1000 + 60, UTC)
ROLE = "relance_relay_fixture"
TABLES = (
    ("ingest", "messages"),
    ("ingest", "events"),
    ("ingest", "conversations"),
    ("crm", "items"),
    ("knowledge", "candidates"),
    ("knowledge", "notes"),
)


@pytest.fixture
def relay_url() -> Iterator[str]:
    """A login that holds exactly the deployed relay grants."""
    url = os.environ["DATABASE_URL"]
    migrate(url)
    password = token_hex(24)
    clear = "TRUNCATE relay.outbound, relay.outbound_refs, relay.commands, relay.highlights"
    with psycopg.connect(url) as connection:
        connection.execute(clear)
        connection.execute("UPDATE relay.command_rate SET attempts = '{}', told_at = NULL")
        connection.execute(
            "CREATE OR REPLACE VIEW core.compose_deployment AS "
            "SELECT value FROM core.settings WHERE key = 'compose_deployment'"
        )
        connection.execute(f"CREATE ROLE {ROLE} LOGIN PASSWORD '{password}'")
        for grant in GRANTS:
            if "relance_relay" in grant:
                connection.execute(grant.replace("relance_relay", ROLE))
    try:
        yield make_conninfo(url, user=ROLE, password=password)
    finally:
        with psycopg.connect(url) as connection:
            connection.execute(clear)
            connection.execute(f"DROP OWNED BY {ROLE}")
            connection.execute(f"DROP ROLE {ROLE}")


@pytest.fixture
def signal_socket(tmp_path: Path) -> Iterator[Path]:
    path = tmp_path / "signal.sock"
    process = subprocess.Popen(
        [sys.executable, str(SERVER), "--socket", str(path), "--mode", "silent"]
    )
    try:
        for _ in range(100):
            if path.exists():
                break
            time.sleep(0.02)
        yield path
    finally:
        process.terminate()
        process.wait(timeout=5)


def counts() -> list[int]:
    with psycopg.connect(os.environ["DATABASE_URL"]) as connection:
        found = []
        for schema, table in TABLES:
            query = sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier(schema, table))
            row = connection.execute(query).fetchone()
            assert row is not None
            found.append(row[0])
        return found


def commands() -> list[tuple[Any, ...]]:
    with psycopg.connect(os.environ["DATABASE_URL"]) as connection:
        return connection.execute(
            "SELECT verb, outcome FROM relay.commands ORDER BY received_ts_ms"
        ).fetchall()


class Recording(Relay):
    """Keep every frame the gateway delivered, once it has been handled."""

    def __init__(self, *args: Any, **options: Any) -> None:
        super().__init__(*args, **options)
        self.frames: list[dict[str, Any]] = []

    async def handle(self, frame: dict[str, Any]) -> None:
        await super().handle(frame)
        self.frames.append(frame)


async def until(relay: Recording, frames: int) -> None:
    async with asyncio.timeout(10):
        while len(relay.frames) < frames:
            await asyncio.sleep(0.02)


@pytest.mark.parametrize("notify", [False, True])
def test_replaying_every_output_through_the_gateway_creates_nothing(
    relay_url: str, signal_socket: Path, notify: bool
) -> None:
    key = AESGCM.generate_key(bit_length=256)
    ingest = IngestStore(os.environ["DATABASE_URL"], FieldProtector(key), OWNER)
    ingest.enable(CONTACT, "direct", "Synthetic contact", knowledge=True)
    tokens = GatewayTokens(*(token_hex(24) for _ in range(3)))
    adapter = SignalAdapter(signal_socket, OWNER, notify_self=notify)
    server = uvicorn.Server(
        uvicorn.Config(create_app(adapter, tokens), host="127.0.0.1", port=0, log_level="error")
    )
    thread = threading.Thread(target=server.run)
    thread.start()
    store = RelayStore(relay_url)
    executed: list[Command] = []

    async def dispatch(command: Command, refs: tuple[Ref, ...]) -> Message | None:
        executed.append(command)
        return Message("ack", "done 12", (Ref("item", 12),))

    async def run() -> None:
        while not server.started:
            await asyncio.sleep(0.02)
        port = server.servers[0].sockets[0].getsockname()[1]
        async with httpx2.AsyncClient(
            base_url=f"http://127.0.0.1:{port}", timeout=httpx2.Timeout(10, read=None)
        ) as client:
            relay = Recording(
                store, client, tokens.send, OWNER, dispatch=dispatch, clock=lambda: NOW
            )
            tasks = [
                asyncio.create_task(follow(relay, store, client, tokens.self_stream)),
                asyncio.create_task(pull_once(client, ingest, tokens.ingest)),
            ]
            try:
                # Wait until both streams are open, using text that is no command.
                async with asyncio.timeout(10):
                    while not relay.frames:
                        await adapter.send_self("Example probe")
                        await asyncio.sleep(0.1)
                before = counts()
                seen = len(relay.frames)
                texts = ["done 12", "approve 5", "note Example", "open", "\ndigest", "1. Example"]
                for text in texts:
                    await relay.post(Message("digest", text, (Ref("item", 12),)))
                await until(relay, seen + len(texts))
                outputs = relay.frames[seen:]
                assert [f["dataMessage"]["message"] for f in outputs] == [
                    f"Relance: {text}" for text in texts
                ]
                for output in outputs:
                    assert store.sent_refs(output["timestamp"]) == (Ref("item", 12),)
                # Replay the same text again, now under timestamps the relay never recorded.
                for output in outputs:
                    await adapter.send_self(output["dataMessage"]["message"])
                    assert ingest.ingest(output) is None
                    await relay.handle(output)
                await until(relay, seen + 3 * len(texts))
                assert not executed and not commands() and counts() == before

                # The same path does run what the owner types, once, and its answer is inert.
                seen = len(relay.frames)
                await adapter.send_self("done 12")
                await until(relay, seen + 2)
                command = next(
                    f for f in relay.frames[seen:] if f["dataMessage"]["message"] == "done 12"
                )
                await relay.handle(command)
                assert executed == [Command(Verb.DONE, ref=12)]
                assert commands() == [("done", "done")] and counts() == before
            finally:
                for task in tasks:
                    task.cancel()
                    with suppress(asyncio.CancelledError):
                        await task

    try:
        asyncio.run(run())
    finally:
        server.should_exit = True
        thread.join(timeout=10)


def frame(text: str, stamp: int) -> dict[str, Any]:
    data = {"timestamp": stamp, "message": text}
    return {"sourceUuid": str(OWNER), "timestamp": stamp, "dataMessage": data}


def test_repeated_and_old_commands_do_not_run_even_after_a_restart(relay_url: str) -> None:
    executed: list[Command] = []

    async def dispatch(command: Command, refs: tuple[Ref, ...]) -> Message | None:
        executed.append(command)
        if command.verb == Verb.OPEN:
            raise asyncio.CancelledError  # The process stops while the command runs.
        return None

    async def deliver(text: str, stamp: int) -> None:
        async with httpx2.AsyncClient() as client:  # A new relay each time, as after a restart.
            relay = Relay(
                RelayStore(relay_url),
                client,
                "example",
                OWNER,
                dispatch=dispatch,
                clock=lambda: NOW,
            )
            with suppress(asyncio.CancelledError):
                await relay.handle(frame(text, stamp))

    async def run() -> None:
        old = START - 24 * 60 * 60 * 1000
        for _ in range(2):
            await deliver("digest", old)
            await deliver("done 12", START)
            await deliver("open", START + 1)
        await asyncio.gather(*(deliver("why 12", START + 2) for _ in range(8)))

    asyncio.run(run())
    assert [command.verb for command in executed] == [Verb.DONE, Verb.OPEN, Verb.WHY]
    assert commands() == [
        ("digest", "expired"),
        ("done", "done"),
        ("open", "received"),
        ("why", "done"),
    ]


def test_an_interrupted_send_leaves_an_unconfirmed_row(relay_url: str) -> None:
    store = RelayStore(relay_url)
    assert store.ready()
    first, second = (
        store.begin("digest", [Ref("item", 12), Ref("candidate", 5)]),
        store.begin("ack", []),
    )
    store.confirm(second, START)
    assert store.sent_refs(START) == ()
    assert store.sent_refs(START + 1) is None
    store.confirm(first, START + 1)
    assert store.sent_refs(START + 1) == (Ref("candidate", 5), Ref("item", 12))
    third = store.begin("digest", [])
    with pytest.raises(psycopg.errors.UniqueViolation):
        store.confirm(third, START)
    with psycopg.connect(os.environ["DATABASE_URL"]) as connection:
        assert connection.execute(
            "SELECT id FROM relay.outbound WHERE sent_ts_ms IS NULL"
        ).fetchall() == [(third,)]


def test_the_relay_role_reaches_only_its_own_records(relay_url: str) -> None:
    with psycopg.connect(relay_url) as connection:
        reachable = connection.execute(
            "SELECT n.nspname || '.' || c.relname FROM pg_class c "
            "JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname IN ('ingest', 'crm', 'knowledge', 'relay', 'core') "
            "AND c.relkind IN ('r', 'v', 'm', 'p') "
            "AND has_any_column_privilege(c.oid, 'SELECT, INSERT, UPDATE, REFERENCES') ORDER BY 1"
        ).fetchall()
        assert reachable == [
            ("core.compose_deployment",),
            ("relay.command_rate",),
            ("relay.commands",),
            ("relay.highlights",),
            ("relay.outbound",),
            ("relay.outbound_refs",),
        ]
        callable_ = connection.execute(
            "SELECT n.nspname || '.' || p.proname FROM pg_proc p "
            "JOIN pg_namespace n ON n.oid = p.pronamespace "
            "WHERE n.nspname IN ('ingest', 'crm', 'knowledge', 'relay', 'core') "
            "AND has_schema_privilege(n.oid, 'USAGE') "
            # The ones that run as their owner. Trigger functions cannot be called directly.
            "AND p.prosecdef AND p.prorettype <> 'trigger'::regtype "
            "AND has_function_privilege(p.oid, 'EXECUTE') ORDER BY 1"
        ).fetchall()
        assert [name for (name,) in callable_] == [
            "core.relay_audit_command",
            "crm.follow_people",
            "crm.follow_snoozed",
            "crm.follow_vips",
            "crm.reconnect",
            "crm.relay_dismiss_reconnect",
            "crm.relay_items",
            "crm.relay_lock_item",
            "crm.relay_number_people",
            "crm.relay_put_off",
            "crm.relay_save_item",
            "crm.relay_set_tier",
            "crm.relay_skip",
            "crm.relay_talked",
            "crm.relay_toggle_ignored",
            "ingest.relay_contacts",
            "knowledge.relay_add_note",
            "knowledge.relay_candidate_channel",
            "knowledge.relay_count_notes",
            "knowledge.relay_decide_candidate",
            "relay.open_items",
            "relay.pending_candidates",
            "relay.relay_request_suggestion",
            "relay.request_draft",
            "relay.take_draft",
            "relay.take_suggestion",
        ]
    for statement in (
        "SELECT body_enc FROM ingest.messages",
        "SELECT summary FROM crm.items",
        "SELECT value FROM core.settings",
        "DELETE FROM relay.commands",
        "DELETE FROM relay.outbound",
        "UPDATE relay.commands SET received_ts_ms = 1",
        "UPDATE relay.outbound_refs SET ref = 1",
        "UPDATE relay.highlights SET claimed_at = now()",
        f"SELECT knowledge.candidate_source_problem('{uuid4()}', '{uuid4()}')",
    ):
        with (
            psycopg.connect(relay_url) as connection,
            pytest.raises(psycopg.errors.InsufficientPrivilege),
        ):
            connection.execute(statement.encode())
