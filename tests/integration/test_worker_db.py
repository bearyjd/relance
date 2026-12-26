"""Run the worker's jobs as its restricted database role, under a controlled clock."""

import asyncio
import os
import secrets
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import httpx2
import psycopg
import pytest
from psycopg import sql
from psycopg.rows import dict_row
from sqlalchemy.engine import make_url

from relance.crm import items as items_module
from relance.crm.items import Action, ItemStore
from relance.db.fields import FieldProtector
from relance.db.limits import LIMITS
from relance.db.migrate import migrate
from relance.deploy import GRANTS
from relance.extraction.queue import ExtractionQueue
from relance.extraction.reader import IngestReader
from relance.extraction.redactions import DerivedRedactions, SourceEvent
from relance.ingest.app import create_app
from relance.ingest.store import IngestStore
from relance.knowledge import candidates as knowledge
from relance.knowledge.candidates import CandidateStore
from relance.worker import Job, Worker, build_jobs

OWNER = UUID("00000000-0000-4000-8000-000000000001")
TOKEN = "synthetic-worker-token"  # noqa: S105 - fixture value


@dataclass
class Stack:
    admin: str
    worker: str
    store: IngestStore

    def run(self, now: datetime, *, crm: bool = True, know: bool = True) -> dict[str, int]:
        """Start a new worker, run each job once at the given time, and stop it again."""
        handled: dict[str, int] = {}

        async def once() -> None:
            transport = httpx2.ASGITransport(app=create_app(self.store, TOKEN))
            reader = IngestReader("http://ingest", TOKEN, transport=transport)
            jobs = build_jobs(self.worker, reader, crm=crm, knowledge=know, keep_days=90)
            try:
                for job in jobs:

                    async def record(at: datetime, job: Job = job) -> int:
                        handled[job.name] = await job.run(at)
                        return handled[job.name]

                    recorded = Job(job.name, job.every, record)
                    await Worker([recorded], clock=lambda: now).step(recorded)
            finally:
                await reader.aclose()

        asyncio.run(once())
        return handled

    def rows(self, query: str, *values: object) -> list[tuple[Any, ...]]:
        with psycopg.connect(self.admin) as connection:
            return connection.execute(query, values).fetchall()

    def value(self, query: str, *values: object) -> Any:
        return self.rows(query, *values)[0][0]

    def conversation(self) -> tuple[str, UUID]:
        sender = str(uuid4())
        return sender, self.store.enable(sender, "direct", "Synthetic scope", knowledge=True)

    def item(self, scope: UUID, kind: str = "ask", *, created: datetime | None = None) -> UUID:
        at = created or datetime.now(UTC)
        return UUID(
            str(
                self.value(
                    "INSERT INTO crm.items (kind, channel, conversation_id, summary, confidence, "
                    "created_at, updated_at) VALUES (%s, 'signal', %s, 'Synthetic item', 0.9, "
                    "%s, %s) RETURNING id",
                    kind,
                    scope,
                    at,
                    at,
                )
            )
        )

    def candidate(self, scope: UUID) -> UUID:
        return UUID(
            str(
                self.value(
                    "INSERT INTO knowledge.candidates (kind, conversation_id, subject, body, "
                    "confidence) VALUES ('decision', %s, 'Synthetic', 'Fixture text', 0.9) "
                    "RETURNING id",
                    scope,
                )
            )
        )

    def act(self, scope: UUID, item: UUID, action: Action, until: datetime | None = None) -> None:
        ref = self.value("SELECT ref FROM crm.items WHERE id = %s", item)
        ItemStore(self.admin).apply_owner_action(scope, ref, action, until=until)

    def events(self, item: UUID) -> list[tuple[Any, ...]]:
        return self.rows(
            "SELECT actor, event, from_status, to_status FROM crm.item_events "
            "WHERE item_id = %s ORDER BY id",
            item,
        )


@pytest.fixture
def stack() -> Iterator[Stack]:
    admin_url = os.environ["DATABASE_URL"]
    suffix = uuid4().hex
    name, role, password = f"relance_worker_{suffix}", f"worker_{suffix}", secrets.token_hex(16)
    with psycopg.connect(admin_url, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        admin.execute(
            sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                sql.Identifier(role), sql.Literal(password)
            )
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
                    if "relance_worker" in grant:
                        connection.execute(grant.replace("relance_worker", role))
            restricted = url.set(username=role, password=password)
            yield Stack(
                database,
                restricted.render_as_string(hide_password=False),
                IngestStore(database, FieldProtector(secrets.token_bytes(32)), OWNER),
            )
        finally:
            admin.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(name)))
            admin.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(role)))


def test_every_worker_connection_bounds_a_vanished_database(
    stack: Stack, monkeypatch: pytest.MonkeyPatch
) -> None:
    sender, scope = stack.conversation()
    erased = say(stack, sender, 0, "Erased fixture")
    settings: list[dict[str, str]] = []
    connect = psycopg.connect

    def record(url: str, **options: Any) -> Any:
        connection = connect(url, **options)
        if url == stack.worker:
            settings.append(connection.info.get_parameters())
        return connection

    monkeypatch.setattr(psycopg, "connect", record)
    assert set(stack.run(datetime.now(UTC))) == {
        "collect",
        "advance_purges",
        "wake_items",
        "age_out_items",
        "expire_candidates",
        "expire_bodies",
        "prune_drafts",
    }
    assert ExtractionQueue(stack.worker).pending() == 1
    DerivedRedactions(stack.worker).apply(SourceEvent("message.erased", scope, erased))
    # One for a purge step, two for collection, one for each transition, retention and drafts,
    # one for health, one redaction.
    assert len(settings) == 10
    for used in settings:
        assert {name: used.get(name) for name in LIMITS} == {
            name: str(value) for name, value in LIMITS.items()
        }


def say(stack: Stack, sender: str, offset: int, text: str) -> UUID:
    message = stack.store.ingest(
        {
            "sourceUuid": sender,
            "dataMessage": {"timestamp": 1760000000000 + offset, "message": text},
        }
    )
    assert message is not None
    return message


@pytest.mark.parametrize("crm,know", [(True, True), (False, True), (True, False), (False, False)])
def test_collection_keeps_work_and_erases_derivatives_for_every_consumer_setting(
    stack: Stack, crm: bool, know: bool
) -> None:
    sender, scope = stack.conversation()
    kept, erased = say(stack, sender, 0, "Kept fixture"), say(stack, sender, 1, "Erased fixture")
    item, candidate = stack.item(scope), stack.candidate(scope)
    correction = uuid4()
    with psycopg.connect(stack.admin) as connection:
        connection.execute("INSERT INTO crm.item_sources VALUES (%s, %s)", (item, erased))
        connection.execute(
            "INSERT INTO knowledge.candidate_dependencies (candidate_id, message_id) "
            "VALUES (%s, %s)",
            (candidate, erased),
        )
        connection.execute(
            "UPDATE knowledge.candidates SET status = 'approved', decided_at = now() WHERE id = %s",
            (candidate,),
        )
        note = connection.execute(
            "INSERT INTO knowledge.notes (candidate_id, conversation_id, origin, subject, body) "
            "VALUES (%s, %s, 'candidate', 'Synthetic', 'Fixture text') RETURNING id",
            (candidate, scope),
        ).fetchone()
        assert note is not None
        connection.execute(
            "INSERT INTO knowledge.sink_deliveries (note_id, sink, op) "
            "VALUES (%s, 'vault', 'upsert')",
            note,
        )
        # A correction captured from the message that is edited below.
        connection.execute(
            "INSERT INTO crm.corrections (id, action, conversation_id, source_message_ids, "
            "input_enc, wrong_enc, right_enc) VALUES (%s, 'wrong', %s, %s, '', '', '')",
            (correction, scope, [kept]),
        )
        connection.execute(
            "INSERT INTO crm.correction_sources (correction_id, message_id) VALUES (%s, %s)",
            (correction, kept),
        )
    now = datetime.now(UTC)
    assert stack.run(now, crm=crm, know=know)["collect"] == 2
    assert stack.value("SELECT count(*) FROM core.extraction_pending") == 2

    stack.store.ingest(
        {
            "sourceUuid": sender,
            "editMessage": {
                "targetSentTimestamp": 1760000000000,
                "dataMessage": {"timestamp": 1760000000500, "message": "Edited fixture"},
            },
        }
    )
    stack.store.ingest(
        {
            "sourceUuid": sender,
            "dataMessage": {
                "timestamp": 1760000000600,
                "remoteDelete": {"targetTimestamp": 1760000000001},
            },
        }
    )
    assert stack.run(now, crm=crm, know=know)["collect"] == 2
    assert stack.run(now, crm=crm, know=know)["collect"] == 0
    assert stack.rows("SELECT summary, source_redacted FROM crm.items") == [
        ("Source deleted", True)
    ]
    assert stack.rows("SELECT subject, body, status FROM knowledge.candidates") == [
        ("Source deleted", "", "retracted")
    ]
    assert stack.rows("SELECT subject, body FROM knowledge.notes") == [("Source deleted", "")]
    assert stack.rows("SELECT op FROM knowledge.sink_deliveries") == [("retract",)]
    assert stack.value("SELECT count(*) FROM crm.corrections") == 0
    # The remaining message still waits for extraction: never leased, attempted or acknowledged.
    assert stack.rows("SELECT message_id, attempts, lease_id FROM core.extraction_pending") == [
        (kept, 0, None)
    ]
    assert stack.value("SELECT count(*) FROM core.llm_calls") == 0


def test_snoozed_items_wake_once_at_their_time(stack: Stack) -> None:
    _, scope = stack.conversation()
    item, later = stack.item(scope), stack.item(scope)
    until = datetime.now(UTC).replace(microsecond=0) + timedelta(days=1)
    stack.act(scope, item, Action.SNOOZE, until)
    stack.act(scope, later, Action.SNOOZE, until + timedelta(days=1))
    assert stack.run(until - timedelta(microseconds=1))["wake_items"] == 0
    assert stack.run(until)["wake_items"] == 1
    assert stack.run(until)["wake_items"] == 0
    assert stack.rows("SELECT status, snoozed_until FROM crm.items WHERE id = %s", item) == [
        ("open", None)
    ]
    assert stack.value("SELECT status FROM crm.items WHERE id = %s", later) == "snoozed"
    assert stack.events(item) == [
        ("user", "snooze", "open", "snoozed"),
        ("system", "wake", "snoozed", "open"),
    ]


def test_only_untouched_open_fyi_items_age_out(stack: Stack) -> None:
    _, scope = stack.conversation()
    created = datetime.now(UTC) - timedelta(days=7)
    fyi, ask = stack.item(scope, "fyi", created=created), stack.item(scope, created=created)
    snoozed = stack.item(scope, "fyi", created=created)
    until = datetime.now(UTC) + timedelta(days=20)
    stack.act(scope, snoozed, Action.SNOOZE, until)
    assert stack.run(created + timedelta(days=7, microseconds=-1))["age_out_items"] == 0
    assert stack.run(created + timedelta(days=7))["age_out_items"] == 1
    assert stack.rows("SELECT status, resolution FROM crm.items WHERE id = %s", fyi) == [
        ("done", "aged_out")
    ]
    assert stack.events(fyi) == [("system", "aged_out", "open", "done")]
    # An owner's undo is not reverted on the next run, and a woken item stays visible.
    stack.act(scope, fyi, Action.UNDO)
    assert stack.run(datetime.now(UTC) + timedelta(days=6))["age_out_items"] == 0
    assert stack.run(datetime.now(UTC) + timedelta(days=8))["age_out_items"] == 1
    woken = stack.run(until)
    assert (woken["wake_items"], woken["age_out_items"]) == (1, 0)
    assert stack.run(until + timedelta(days=7))["age_out_items"] == 1
    assert stack.events(ask) == []


def test_untouched_candidates_expire_and_lose_their_text(stack: Stack) -> None:
    _, scope = stack.conversation()
    candidate = stack.candidate(scope)
    updated = stack.value("SELECT updated_at FROM knowledge.candidates WHERE id = %s", candidate)
    assert stack.run(updated + timedelta(days=30, microseconds=-1))["expire_candidates"] == 0
    due = updated + timedelta(days=30)
    assert stack.run(due)["expire_candidates"] == 1
    assert stack.run(due)["expire_candidates"] == 0
    assert stack.rows("SELECT status, subject, body, updated_at FROM knowledge.candidates") == [
        ("expired", "", "", due)
    ]
    assert stack.rows(
        "SELECT actor, event, from_status, to_status, at FROM knowledge.candidate_events"
    ) == [("system", "expire", "pending", "expired", due)]


def test_a_crash_mid_batch_changes_nothing_and_a_restart_finishes(
    stack: Stack, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, scope = stack.conversation()
    until = datetime.now(UTC) + timedelta(days=1)
    items = [stack.item(scope) for _ in range(3)]
    for item in items:
        stack.act(scope, item, Action.SNOOZE, until)
    plan, planned = items_module.plan_transition, 0

    def crash(*args: Any, **kwargs: Any) -> Any:
        nonlocal planned
        planned += 1
        if planned == 3:
            raise RuntimeError("Synthetic crash")
        return plan(*args, **kwargs)

    with monkeypatch.context() as local:
        local.setattr(items_module, "plan_transition", crash)
        results = stack.run(until)
    # The failed job rolled back whole, and the jobs after it still ran.
    assert "wake_items" not in results and results["expire_candidates"] == 0
    assert stack.rows("SELECT DISTINCT status FROM crm.items") == [("snoozed",)]
    assert stack.run(until)["wake_items"] == 3
    assert all([row[1] for row in stack.events(item)] == ["snooze", "wake"] for item in items)


def test_concurrent_workers_apply_each_transition_once(stack: Stack) -> None:
    _, scope = stack.conversation()
    due = datetime.now(UTC) + timedelta(days=31)
    fyis = [stack.item(scope, "fyi") for _ in range(40)]
    for _ in range(40):
        stack.candidate(scope)
    with ThreadPoolExecutor(max_workers=3) as pool:
        runs = list(pool.map(lambda _: stack.run(due), range(3)))
    assert sum(run["age_out_items"] for run in runs) == 40
    assert sum(run["expire_candidates"] for run in runs) == 40
    assert all(len(stack.events(item)) == 1 for item in fyis)
    assert stack.value("SELECT count(*) FROM knowledge.candidate_events") == 40


def test_an_owner_action_in_progress_wins_over_the_scheduled_transition(stack: Stack) -> None:
    _, scope = stack.conversation()
    now = datetime.now(UTC)
    asleep, fyi = stack.item(scope), stack.item(scope, "fyi")
    candidate = stack.candidate(scope)
    stack.act(scope, asleep, Action.SNOOZE, now + timedelta(days=1))
    due = now + timedelta(days=31)
    refs = dict(stack.rows("SELECT id, ref FROM crm.items"))
    candidate_ref = stack.value("SELECT ref FROM knowledge.candidates")
    store = ItemStore(stack.admin)
    with psycopg.connect(stack.admin, row_factory=dict_row) as owner:
        for item in (asleep, fyi):
            store.apply_owner_action(scope, refs[item], Action.DONE, transaction=owner)
        CandidateStore(stack.admin).decide(
            scope,
            candidate_ref,
            knowledge.Action.REJECT,
            expected_revision=1,
            transaction=owner,
        )
        # The jobs skip the locked rows instead of waiting for the owner's transaction.
        blocked = stack.run(due)
        assert (blocked["wake_items"], blocked["age_out_items"]) == (0, 0)
        assert blocked["expire_candidates"] == 0
    after = stack.run(now + timedelta(days=2))
    assert (after["wake_items"], after["age_out_items"], after["expire_candidates"]) == (0, 0, 0)
    assert stack.rows("SELECT DISTINCT status, resolution FROM crm.items") == [("done", "user")]
    assert stack.value("SELECT status FROM knowledge.candidates WHERE id = %s", candidate) == (
        "rejected"
    )


def test_disabling_one_consumer_leaves_the_other_running(stack: Stack) -> None:
    _, scope = stack.conversation()
    due = datetime.now(UTC) + timedelta(days=31)
    item, candidate = stack.item(scope, "fyi"), stack.candidate(scope)

    def states() -> tuple[str, str]:
        return (
            stack.value("SELECT status FROM crm.items WHERE id = %s", item),
            stack.value("SELECT status FROM knowledge.candidates WHERE id = %s", candidate),
        )

    stack.run(due, crm=False, know=False)
    assert states() == ("open", "pending")
    stack.run(due, crm=False)
    assert states() == ("open", "expired")
    second = stack.candidate(scope)
    stack.run(due, know=False)
    assert states() == ("done", "expired")
    assert stack.value("SELECT status FROM knowledge.candidates WHERE id = %s", second) == "pending"


@pytest.mark.parametrize(
    "statement",
    [
        "INSERT INTO crm.items (kind) VALUES ('ask')",
        "DELETE FROM crm.items",
        "SELECT summary FROM crm.items",
        "INSERT INTO knowledge.candidates (kind) VALUES ('decision')",
        "INSERT INTO knowledge.notes (origin) VALUES ('web')",
        "SELECT body FROM knowledge.notes",
        "SELECT input_enc FROM crm.corrections",
        "SELECT author_key FROM ingest.messages",
        "UPDATE ingest.messages SET edited_at = now()",
        "SELECT 1 FROM ingest.conversations",
        "SELECT 1 FROM ingest.identities",
        "SELECT 1 FROM core.settings",
        "SELECT 1 FROM core.web_sessions",
        "DELETE FROM crm.item_events",
    ],
)
def test_worker_role_cannot_create_derivatives_or_read_private_text(
    stack: Stack, statement: str
) -> None:
    with (
        psycopg.connect(stack.worker) as connection,
        pytest.raises(psycopg.errors.InsufficientPrivilege),
    ):
        connection.execute(statement)
