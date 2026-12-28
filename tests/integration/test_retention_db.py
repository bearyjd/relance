"""Expire message bodies as the restricted worker role, under a simulated clock (P5-03)."""

import asyncio
import os
import secrets
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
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

import relance.db.migrate as migrate_module
from relance import worker as worker_module
from relance.db.fields import FieldProtector
from relance.db.migrate import migrate
from relance.deploy import GRANTS
from relance.extraction.reader import IngestReader
from relance.ingest.app import create_app
from relance.ingest.matrix_events import Edit, Event, Message, Redaction
from relance.ingest.matrix_store import MatrixStore
from relance.ingest.retention import expire_bodies
from relance.ingest.whatsapp_export import Export, parse_export
from relance.ingest.whatsapp_import import import_export
from relance.knowledge.vault import VaultSink
from relance.web.knowledge_views import KnowledgeViews

OWNER = UUID("00000000-0000-4000-8000-000000000001")
TOKEN = "synthetic-retention-token"  # noqa: S105 - fixture value
STORED = datetime(2026, 3, 1, 12, tzinfo=UTC)
DAYS = 90
DUE = STORED + timedelta(days=DAYS)
TICK = timedelta(microseconds=1)
SENT = 1760000000000
ROOM = "!enabled:example.test"
DANA = "@dana:example.test"
SERVICES = ("web", "ingest", "worker", "relay", "vault", "backup")


@dataclass
class Stack:
    admin: str
    urls: dict[str, str]
    store: MatrixStore
    protector: FieldProtector
    vault: Path

    def rows(self, query: str, *values: object) -> list[tuple[Any, ...]]:
        with psycopg.connect(self.admin) as connection:
            return connection.execute(query.encode(), values or None).fetchall()

    def run(self, query: str, *values: object) -> None:
        with psycopg.connect(self.admin) as connection:
            connection.execute(query.encode(), values or None)

    def work(self, now: datetime, *, days: int = DAYS) -> None:
        """Start a worker, run every job until it is idle at the given time, and stop it."""

        async def once() -> None:
            transport = httpx2.ASGITransport(app=create_app(self.store, TOKEN))
            reader = IngestReader("http://ingest", TOKEN, transport=transport)
            jobs = worker_module.build_jobs(
                self.urls["worker"], reader, crm=False, knowledge=False, keep_days=days
            )
            worker = worker_module.Worker(jobs, clock=lambda: now)
            try:
                for job in sorted(jobs, key=lambda job: job.name == "collect"):
                    while await worker.step(job) == 0:
                        pass
                assert not any(state.failures for state in worker.states.values())
            finally:
                await reader.aclose()

        asyncio.run(once())

    def conversation(self) -> tuple[str, UUID]:
        sender = str(uuid4())
        return sender, self.store.enable(sender, "direct", "Synthetic scope", knowledge=True)

    def say(self, sender: str, offset: int = 0, at: datetime = STORED, **extra: object) -> UUID:
        payload = {"timestamp": SENT + offset, "message": f"Synthetic {offset}", **extra}
        message = self.store.ingest({"sourceUuid": sender, "dataMessage": payload})
        assert message is not None
        self.run("UPDATE ingest.messages SET stored_at = %s WHERE id = %s", at, message)
        return message

    def delete(self, sender: str, offset: int = 0) -> UUID | None:
        payload = {
            "timestamp": SENT + offset + 100_000,
            "remoteDelete": {"targetTimestamp": SENT + offset},
        }
        return self.store.ingest({"sourceUuid": sender, "dataMessage": payload})

    def item(self, scope: UUID, message: UUID) -> UUID:
        [[item]] = self.rows(
            "INSERT INTO crm.items (kind, channel, conversation_id, summary, confidence, due_hint) "
            "VALUES ('ask', 'signal', %s, 'Synthetic item', 0.9, 'Friday') RETURNING id",
            scope,
        )
        self.run("INSERT INTO crm.item_sources VALUES (%s, %s)", item, message)
        return UUID(str(item))

    def candidate(self, scope: UUID, message: UUID, subject: str) -> int:
        [[candidate, ref]] = self.rows(
            "INSERT INTO knowledge.candidates (kind, conversation_id, subject, body, confidence) "
            "VALUES ('decision', %s, %s, 'Fixture text', 0.9) RETURNING id, ref",
            scope,
            subject,
        )
        for table in ("candidate_sources", "candidate_dependencies"):
            self.run(
                f"INSERT INTO knowledge.{table} (candidate_id, message_id, source_version_set) "  # noqa: S608
                "VALUES (%s, %s, true)",
                candidate,
                message,
            )
        return int(ref)

    def decide(self, scope: UUID, ref: int, action: str) -> str | None:
        [[code]] = self.rows(
            "SELECT code FROM knowledge.decide_candidate(%s, %s, %s, "
            "(SELECT revision FROM knowledge.candidates WHERE ref = %s), NULL, NULL)",
            scope,
            ref,
            action,
            ref,
        )
        return None if code is None else str(code)

    def state(self, message: UUID) -> tuple[bool, str | None]:
        [[present, reason]] = self.rows(
            "SELECT body_enc IS NOT NULL, erased_reason FROM ingest.messages WHERE id = %s", message
        )
        return present, reason

    def live(self) -> int:
        return int(
            self.rows("SELECT count(*) FROM ingest.messages WHERE body_enc IS NOT NULL")[0][0]
        )

    def expiries(self) -> int:
        return len(self.rows("SELECT 1 FROM ingest.events WHERE type = 'message.expired'"))

    def pages(self) -> tuple[list[str], list[str]]:
        """What the owner sees: subjects waiting for review, and subjects of saved notes."""
        views = KnowledgeViews()
        with psycopg.connect(self.admin, row_factory=dict_row) as connection:
            return (
                views.render_review(connection, lambda rows, _: [row["subject"] for row in rows]),
                views.render_notes(connection, lambda rows, _: [row["subject"] for row in rows]),
            )

    def files(self) -> dict[str, str]:
        VaultSink(self.urls["vault"], self.vault).deliver(now=datetime.now(UTC))
        return {path.name: path.read_text() for path in self.vault.rglob("*") if path.is_file()}


@pytest.fixture
def stack(tmp_path: Path) -> Iterator[Stack]:
    admin_url = os.environ["DATABASE_URL"]
    suffix = uuid4().hex
    name, password = f"relance_retention_{suffix}", secrets.token_hex(16)
    roles = {service: f"{service}_{suffix}" for service in SERVICES}
    with psycopg.connect(admin_url, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        for role in roles.values():
            admin.execute(
                sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                    sql.Identifier(role), sql.Literal(password)
                )
            )
        # Summer time starts between these dates, so a calendar day is not always 24 hours.
        admin.execute(
            sql.SQL("ALTER DATABASE {} SET timezone = 'Europe/Paris'").format(sql.Identifier(name))
        )
        url = make_url(admin_url).set(database=name)
        database = url.render_as_string(hide_password=False)
        try:
            migrate(database)
            with psycopg.connect(database) as connection:
                connection.execute(
                    "CREATE VIEW core.compose_deployment AS SELECT '{}'::jsonb AS value"
                )
                for grant in GRANTS:
                    for service, role in roles.items():
                        grant = grant.replace(f"relance_{service}", role)
                    connection.execute(grant.encode())
            urls = {
                service: url.set(username=role, password=password).render_as_string(
                    hide_password=False
                )
                for service, role in roles.items()
            }
            protector = FieldProtector(secrets.token_bytes(32))
            store = MatrixStore(database, protector, OWNER, set(), set())
            vault = tmp_path / "vault"
            vault.mkdir()
            yield Stack(database, urls, store, protector, vault)
        finally:
            admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))
            for role in roles.values():
                admin.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(role)))


def test_a_body_goes_exactly_at_its_age_whoever_dated_it(stack: Stack) -> None:
    sender, _ = stack.conversation()
    due, younger = stack.say(sender), stack.say(sender, 1, STORED + TICK)
    # The sender dated this one centuries ahead. Only the time it was stored counts.
    ahead = stack.say(sender, 200 * 10**12)
    stack.work(DUE - TICK)
    assert stack.live() == 3 and stack.expiries() == 0
    stack.work(DUE)
    assert stack.state(due) == stack.state(ahead) == (False, "retention")
    assert stack.state(younger) == (True, None)
    stack.work(DUE)
    assert stack.expiries() == 2
    stack.work(DUE + TICK)
    assert stack.live() == 0 and stack.expiries() == 3


def test_the_configured_days_and_a_conversation_limit_apply_even_when_disabled(
    stack: Stack,
) -> None:
    sender, scope = stack.conversation()
    other, longer = stack.conversation()
    message, kept = stack.say(sender), stack.say(other)
    limit = "UPDATE ingest.conversations SET retention_days = %s WHERE id = %s"
    stack.run(limit, 2**31 - 1, longer)
    item = stack.item(scope, message)
    assert stack.rows("SELECT 1 FROM core.extraction_pending") == []
    stack.work(STORED, days=7)
    assert len(stack.rows("SELECT 1 FROM core.extraction_pending")) == 2
    assert stack.store.disable(scope)
    stack.work(STORED + timedelta(days=7) - TICK, days=7)
    assert stack.live() == 2
    stack.work(STORED + timedelta(days=7), days=7)
    assert stack.state(message) == (False, "retention") and stack.state(kept) == (True, None)
    # The consumer hears about it although it may no longer read the conversation.
    assert stack.rows("SELECT message_id FROM core.extraction_pending") == [(kept,)]
    assert stack.rows("SELECT source_redacted FROM crm.items WHERE id = %s", item) == [(False,)]
    stack.run(limit, 1, longer)
    stack.work(STORED + timedelta(days=1), days=DAYS)
    assert stack.state(kept) == (False, "retention")


def test_items_notes_and_vault_files_stay_and_a_later_delete_still_redacts_them(
    stack: Stack,
) -> None:
    sender, scope = stack.conversation()
    message = stack.say(
        sender, attachments=[{"contentType": "text/plain", "size": 1, "filename": "fixture.txt"}]
    )
    reaction = {
        "emoji": "✅",
        "targetAuthorUuid": sender,
        "targetSentTimestamp": SENT,
        "isRemove": False,
    }
    stack.store.ingest(
        {"sourceUuid": sender, "dataMessage": {"timestamp": SENT + 5, "reaction": reaction}}
    )
    stack.item(scope, message)
    approved, rejected, pending = (
        stack.candidate(scope, message, name) for name in ("Approved", "Rejected", "Pending")
    )
    assert stack.decide(scope, approved, "approve") is None
    assert stack.decide(scope, rejected, "reject") is None
    # An example of the owner's feedback quotes the message.
    stack.run(
        "INSERT INTO crm.corrections (id, action, conversation_id, source_message_ids, input_enc, "
        "wrong_enc, right_enc) VALUES (gen_random_uuid(), 'wrong', %s, %s, 'x', 'x', 'x')",
        scope,
        [message],
    )
    kept = {
        table: f"SELECT * FROM {table} ORDER BY id"  # noqa: S608
        for table in (
            "crm.items",
            "crm.item_events",
            "knowledge.candidates",
            "knowledge.candidate_events",
            "knowledge.notes",
        )
    }
    files = stack.files()
    assert len(files) == 1 and stack.pages() == (["Pending"], ["Approved"])
    before = {table: stack.rows(query) for table, query in kept.items()}
    copies = ("ingest.attachments", "ingest.reactions", "crm.corrections")
    assert all(len(stack.rows(f"SELECT 1 FROM {table}")) == 1 for table in copies)  # noqa: S608

    stack.work(DUE)
    assert stack.state(message) == (False, "retention")
    assert {table: stack.rows(query) for table, query in kept.items()} == before
    assert stack.files() == files and stack.pages() == (["Pending"], ["Approved"])
    assert stack.rows("SELECT ref FROM relay.pending_candidates(now())") == [(pending,)]
    assert stack.rows("SELECT summary, hidden FROM crm.relay_items(NULL, NULL)") == [
        ("Synthetic item", False)
    ]
    assert not any(stack.rows(f"SELECT 1 FROM {table}") for table in copies)  # noqa: S608
    assert stack.rows("SELECT 1 FROM core.extraction_pending") == []
    # The review rules still hold: a rejection blocks the same text, and anything else can go on.
    again = stack.candidate(scope, message, "Rejected")
    assert stack.decide(scope, again, "approve") == "rejected_match"
    assert stack.decide(scope, pending, "approve") is None
    assert len(stack.files()) == 2

    # A late edit must not bring text back.
    edit = {
        "sourceUuid": sender,
        "editMessage": {
            "targetSentTimestamp": SENT,
            "dataMessage": {"timestamp": SENT + 9, "message": "Edited"},
        },
    }
    assert stack.store.ingest(edit) is None
    again_sent = {"timestamp": SENT, "message": "Delivered twice"}
    assert stack.store.ingest({"sourceUuid": sender, "dataMessage": again_sent}) is None
    assert stack.state(message) == (False, "retention")

    # The sender's own delete is a different thing, however late it comes.
    assert stack.delete(sender) == message
    assert stack.state(message) == (False, "remote")
    stack.work(DUE)
    assert stack.rows("SELECT summary, source_redacted FROM crm.items") == [
        ("Source deleted", True)
    ]
    assert stack.rows("SELECT DISTINCT body, source_redacted FROM knowledge.notes") == [("", True)]
    for _ in range(3):
        stack.files()
    assert stack.files() == {} and stack.pages() == ([], [])
    assert stack.delete(sender) is None


def test_a_deleted_quote_still_reaches_what_an_expired_reply_led_to(stack: Stack) -> None:
    sender, scope = stack.conversation()
    stack.say(sender, 0, DUE)
    reply = stack.say(sender, 1, quote={"id": SENT, "authorUuid": sender, "text": "ignored"})
    item = stack.item(scope, reply)
    stack.work(DUE)
    assert stack.state(reply) == (False, "retention")
    # A new reply can still point at an expired message: expiry does not lose a quote.
    pointer = {"id": SENT + 1, "authorUuid": sender, "text": "ignored"}
    newer = stack.say(sender, 2, DUE, quote=pointer)
    assert stack.rows(
        "SELECT quote_ts_ms, quote_lost FROM ingest.messages WHERE id = %s", newer
    ) == [(SENT + 1, False)]
    assert stack.delete(sender) is not None
    stack.work(DUE)
    assert stack.rows("SELECT source_redacted FROM crm.items WHERE id = %s", item) == [(True,)]
    # The reply lost its quote after it lost its text, so there is nothing to extract again.
    assert stack.rows("SELECT message_id FROM core.extraction_pending") == [(newer,)]


def export(*lines: str) -> Export:
    parsed = parse_export("\n".join(f"20/12/2019, {line}" for line in lines).encode())
    assert isinstance(parsed, Export)
    return parsed


def test_imported_history_is_kept_from_the_import_and_does_not_come_back(stack: Stack) -> None:
    with psycopg.connect(stack.admin, row_factory=dict_row) as connection:
        scope = stack.store.create_whatsapp(
            "group", "Example chat", knowledge=True, transaction=connection
        )

    def load(digest: str, *lines: str) -> None:
        with psycopg.connect(stack.urls["web"], row_factory=dict_row) as connection:
            import_export(
                connection, stack.protector, scope, export(*lines), digest=digest, owner=None
            )

    lines = ["09:14 - Dana: first", "09:14 - Dana: second", "09:15 - Robin: third"]
    load("one", *lines)
    stack.run("UPDATE ingest.messages SET stored_at = %s", STORED)
    # Years old when it was imported, and still kept for the whole period.
    stack.work(DUE - TICK)
    assert stack.live() == 3
    stack.work(DUE)
    assert stack.live() == 0 and stack.expiries() == 3
    load("two", *lines, "09:16 - Dana: fourth")
    assert stack.live() == 1
    messages = stack.rows("SELECT id FROM ingest.messages WHERE sent_at < '2019-12-20 09:15+00'")
    item = stack.item(scope, messages[0][0])
    load("three", "09:14 - Dana: This message was deleted", *lines[1:], "09:16 - Dana: fourth")
    # The text is gone, so either of the two may be the deleted one.
    assert {stack.state(row[0]) for row in messages} == {(False, "remote")}
    stack.work(DUE)
    assert stack.rows("SELECT source_redacted FROM crm.items WHERE id = %s", item) == [(True,)]
    assert stack.live() == 1
    assert stack.rows("SELECT count(*) FROM ingest.messages WHERE erased_reason = 'retention'") == [
        (1,)
    ]


def test_a_bridged_message_read_late_is_kept_and_a_late_redaction_still_counts(
    stack: Stack,
) -> None:
    with psycopg.connect(stack.admin, row_factory=dict_row) as connection:
        scope = stack.store.enable_bridged(
            ROOM, "direct", "Bridged chat", knowledge=True, transaction=connection
        )
    stack.run("UPDATE ingest.conversations SET enabled_at = '2019-01-01'")

    def bridge(*events: Event) -> None:
        stack.store.apply(ROOM, events, {DANA: "Dana"})

    sent = Message("$one", DANA, 1_577_836_800_000, "text", "Synthetic")
    bridge(sent)
    [[message]] = stack.rows("SELECT id FROM ingest.messages")
    stack.run("UPDATE ingest.messages SET stored_at = %s", STORED)
    item = stack.item(scope, message)
    stack.work(DUE - TICK)
    assert stack.state(message) == (True, None)
    stack.work(DUE)
    bridge(sent, Edit("$two", DANA, sent.stamp + 1, "$one", "text", "Edited"))
    assert stack.state(message) == (False, "retention") and stack.live() == 0
    bridge(Message("$reply", DANA, sent.stamp + 2, "text", "Reply", reply_to="$one"))
    quotes = "SELECT quote_ts_ms, quote_lost FROM ingest.messages WHERE body_enc IS NOT NULL"
    assert stack.rows(quotes) == [(sent.stamp, False)]
    bridge(Redaction("$one"))
    assert stack.state(message) == (False, "remote")
    bridge(Redaction("$one"))
    stack.work(DUE)
    assert stack.rows("SELECT source_redacted FROM crm.items WHERE id = %s", item) == [(True,)]
    assert len(stack.rows("SELECT 1 FROM ingest.events WHERE type = 'message.erased'")) == 1


def test_an_interrupted_run_resumes_and_a_busy_conversation_is_left_for_later(
    stack: Stack, monkeypatch: pytest.MonkeyPatch
) -> None:
    scopes = []
    for _ in range(3):
        sender, scope = stack.conversation()
        scopes.append(scope)
        for offset in range(3):
            stack.say(sender, offset)
    url = stack.urls["worker"]
    connect = psycopg.connect

    class Interrupted:
        """Loses the process after its first batch has committed."""

        def __init__(self, connection: Any) -> None:
            self.connection, self.calls = connection, 0

        def __enter__(self) -> "Interrupted":
            return self

        def __exit__(self, *_: object) -> None:
            self.connection.close()

        def execute(self, *args: Any) -> Any:
            self.calls += 1
            if self.calls == 2:
                raise KeyboardInterrupt
            return self.connection.execute(*args)

    with monkeypatch.context() as patch:
        patch.setattr(psycopg, "connect", lambda *a, **k: Interrupted(connect(*a, **k)))
        with pytest.raises(KeyboardInterrupt):
            expire_bodies(url, days=DAYS, now=DUE, limit=5)
    assert (stack.live(), stack.expiries()) == (6, 3)
    with psycopg.connect(stack.admin) as busy:
        busy.execute("SELECT 1 FROM ingest.conversations WHERE id = %s FOR UPDATE", (max(scopes),))
        assert expire_bodies(url, days=DAYS, now=DUE, limit=2) == 2
        assert expire_bodies(url, days=DAYS, now=DUE, limit=5) == 1
        assert stack.live() == 3
    stack.work(DUE)
    assert (stack.live(), stack.expiries()) == (0, 9)
    assert stack.rows("SELECT 1 FROM core.extraction_pending") == []


def test_only_the_worker_can_expire_bodies_and_only_through_the_function(stack: Stack) -> None:
    call = "SELECT ingest.expire_bodies(%s, %s, %s)"
    for service in set(SERVICES) - {"worker"}:
        with (
            psycopg.connect(stack.urls[service]) as connection,
            pytest.raises(psycopg.errors.InsufficientPrivilege),
        ):
            connection.execute(call, (DUE, 1, 1))
    with psycopg.connect(stack.urls["worker"], autocommit=True) as connection:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            connection.execute("UPDATE ingest.messages SET body_enc = NULL")
        for values in (
            (None, 1, 1),
            (DUE, 0, 1),
            (DUE, 3651, 1),
            (DUE, None, 1),
            (DUE, 1, 0),
            (DUE, 1, 501),
        ):
            with pytest.raises(psycopg.errors.InvalidParameterValue):
                connection.execute(call, values)


def test_the_upgrade_dates_stored_messages_by_their_first_event() -> None:
    original = os.environ["DATABASE_URL"]
    name = f"relance_retention_{uuid4().hex}"
    with psycopg.connect(original, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        url = make_url(original).set(database=name).render_as_string(hide_password=False)
        try:
            engine = create_engine(make_url(url).set(drivername="postgresql+psycopg"))
            config = Config()
            config.set_main_option(
                "script_location", str(Path(migrate_module.__file__).with_name("migrations"))
            )
            with engine.begin() as connection:
                config.attributes["connection"] = connection
                command.upgrade(config, "0024")
            engine.dispose()
            sender = str(uuid4())
            # Written directly: the current writer needs a newer schema.
            with psycopg.connect(url) as connection:
                connection.execute(
                    "WITH scope AS (INSERT INTO ingest.conversations (channel, external_id, type, "
                    "title, enabled, enabled_at) VALUES ('signal', %s, 'direct', 'Synthetic', "
                    "true, now()) RETURNING id), message AS (INSERT INTO ingest.messages "
                    "(conversation_id, channel, from_me, author_key, sent_ts_ms, sent_at, kind, "
                    "body_enc, writer_revision) SELECT id, 'signal', true, 'me', %s, now(), "
                    "'text', 'x', 4 FROM scope RETURNING id, conversation_id) "
                    "INSERT INTO ingest.events (type, conversation_id, message_id) "
                    "SELECT 'message.created', conversation_id, id FROM message",
                    (sender, SENT),
                )
            with psycopg.connect(url) as connection:
                connection.execute("UPDATE ingest.events SET created_at = %s", (STORED,))
            migrate(url)
            with psycopg.connect(url) as connection:
                assert connection.execute(
                    "SELECT stored_at, settled_at FROM ingest.messages"
                ).fetchall() == [(STORED, None)]
                # Later changes are stamped again.
                connection.execute("UPDATE ingest.messages SET edited_at = now()")
                connection.commit()
                assert connection.execute(
                    "SELECT settled_at IS NOT NULL FROM ingest.messages"
                ).fetchall() == [(True,)]
        finally:
            admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))
