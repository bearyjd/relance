import asyncio
import os
import secrets
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import httpx2
import psycopg
import pytest
from psycopg import sql
from psycopg.rows import dict_row
from sqlalchemy.engine import make_url

from relance.crm.corrections import CorrectionStore
from relance.crm.items import Action, InvalidTransition, ItemStore
from relance.db.fields import FieldProtector
from relance.db.migrate import migrate
from relance.extraction import materialize
from relance.extraction.fake import FakeLLM
from relance.extraction.leases import Lease, Leases, LostLease
from relance.extraction.materialize import ProposalWriter, Written
from relance.extraction.output import InvalidProviderOutput
from relance.extraction.pipeline import ExtractionPipeline
from relance.extraction.queue import ExtractionQueue, collect_events
from relance.extraction.reader import IngestReader
from relance.extraction.window import OpenReference, Window, build_window
from relance.ingest.app import create_app
from relance.ingest.store import IngestStore
from relance.ingest.versions import StaleSources
from relance.knowledge.proposals import stage_proposals

OWNER = UUID("00000000-0000-4000-8000-000000000001")
DERIVED = (
    "crm.items",
    "crm.item_sources",
    "crm.item_dependencies",
    "crm.item_classification_sources",
    "crm.item_extracted_sources",
    "crm.item_events",
    "crm.corrections",
    "knowledge.candidates",
    "knowledge.candidate_sources",
    "knowledge.candidate_dependencies",
    "knowledge.candidate_extracted_sources",
    "knowledge.candidate_offers",
    "knowledge.candidate_events",
    "knowledge.notes",
    "knowledge.sink_deliveries",
)


@pytest.fixture(scope="module")
def migrated() -> Iterator[str]:
    """A migrated database that each test copies, because the extraction cursor is global."""
    name = f"relance_writes_{uuid4().hex}"
    with psycopg.connect(os.environ["DATABASE_URL"], autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        try:
            migrate(database(name))
            yield name
        finally:
            admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))


@pytest.fixture
def database_url(migrated: str) -> Iterator[str]:
    name = f"relance_writes_{uuid4().hex}"
    with psycopg.connect(os.environ["DATABASE_URL"], autocommit=True) as admin:
        admin.execute(
            sql.SQL("CREATE DATABASE {} TEMPLATE {}").format(
                sql.Identifier(name), sql.Identifier(migrated)
            )
        )
        try:
            yield database(name)
        finally:
            admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))


def database(name: str) -> str:
    url = make_url(os.environ["DATABASE_URL"]).set(database=name)
    return url.render_as_string(hide_password=False)


def entry(kind: str, who: str, summary: str, *sources: str, **changes: object) -> dict[str, Any]:
    return {
        "kind": kind,
        "who": who,
        "summary": summary,
        "sources": list(sources),
        "confidence": 0.9,
        "directed_at_me": True,
        "due_date": None,
        "due_hint": None,
        "same_as": None,
        **changes,
    }


def settled(ref: int, *sources: str, outcome: str = "done", confidence: float = 0.9) -> object:
    return {"ref": ref, "outcome": outcome, "sources": list(sources), "confidence": confidence}


def answer(items: object = (), resolutions: object = (), knowledge: object = ()) -> object:
    return {
        "items": list(items),  # type: ignore[call-overload]
        "resolutions": list(resolutions),  # type: ignore[call-overload]
        "knowledge": list(knowledge),  # type: ignore[call-overload]
    }


def decision(text: str, *sources: str, **changes: object) -> dict[str, Any]:
    return {
        "kind": "decision",
        "subject": "Fixture",
        "text": text,
        "sources": list(sources),
        "confidence": 0.9,
        **changes,
    }


@dataclass(frozen=True)
class Pass:
    lease: Lease
    window: Window


class Chat:
    """One synthetic conversation driven through the real ingest, queue and lease code."""

    def __init__(self, url: str, *, group: bool = False, knowledge: bool = True) -> None:
        self.url = url
        self.protector = FieldProtector(secrets.token_bytes(32))
        self.ingest = IngestStore(url, self.protector, OWNER)
        self.queue = ExtractionQueue(url)
        self.leases = Leases(url)
        self.writer = ProposalWriter(url)
        self.contact, self.stranger = str(uuid4()), str(uuid4())
        self.group = group
        self.external = "synthetic-group" if group else self.contact
        self.knowledge = knowledge
        self.scope = self.enable()
        self.clock = int(datetime.now(UTC).timestamp() * 1000) - 600_000

    def enable(self) -> UUID:
        return self.ingest.enable(
            self.external,
            "group" if self.group else "direct",
            "Synthetic writes",
            knowledge=self.knowledge,
        )

    def _payload(self, body: dict[str, object]) -> dict[str, object]:
        if self.group:
            body["groupInfo"] = {"groupId": self.external, "type": "DELIVER"}
        return body

    def _envelope(self, author: str, part: dict[str, object]) -> dict[str, object]:
        if author != str(OWNER):
            return {"sourceUuid": author, **part}
        body = part.get("dataMessage")
        sent = dict(body) if isinstance(body, dict) else dict(part)
        if not self.group:
            sent["destinationUuid"] = self.contact
        return {"sourceUuid": author, "syncMessage": {"sentMessage": sent}}

    def say(self, author: str, text: str, *, quote: tuple[str, int] | None = None) -> int:
        self.clock += 1000
        body = self._payload({"timestamp": self.clock, "message": text})
        if quote is not None:
            body["quote"] = {"authorUuid": quote[0], "id": quote[1]}
        assert self.ingest.ingest(self._envelope(author, {"dataMessage": body})) is not None
        return self.clock

    def them(self, text: str) -> int:
        return self.say(self.contact, text)

    def me(self, text: str, *, quote: tuple[str, int] | None = None) -> int:
        return self.say(str(OWNER), text, quote=quote)

    def edit(self, target: int, text: str, *, author: str | None = None) -> None:
        self.clock += 1000
        body = self._payload({"timestamp": self.clock, "message": text})
        change: dict[str, object] = {
            "editMessage": {"targetSentTimestamp": target, "dataMessage": body}
        }
        assert self.ingest.ingest(self._envelope(author or self.contact, change)) is not None

    def catch_up(self) -> None:
        """Date the next message after everything the owner has done so far."""
        self.clock = max(self.clock, int(datetime.now(UTC).timestamp() * 1000))

    def close(self, summary: str, action: Action) -> None:
        [ref] = [row["ref"] for row in self.items() if row["summary"] == summary]
        ItemStore(self.url).apply_owner_action(self.scope, ref, action)

    def erase(self, target: int, *, author: str | None = None) -> None:
        self.clock += 1000
        body = self._payload(
            {
                "timestamp": self.clock,
                "remoteDelete": {"targetTimestamp": target, "timestamp": self.clock},
            }
        )
        envelope = {"sourceUuid": author or self.contact, "dataMessage": body}
        assert self.ingest.ingest(envelope) is not None

    def message(self, sent: int) -> UUID:
        return UUID(
            str(self.rows("SELECT id FROM ingest.messages WHERE sent_ts_ms = %s", sent)[0]["id"])
        )

    def rows(self, query: str, *values: object) -> list[dict[str, Any]]:
        with psycopg.connect(self.url, row_factory=dict_row) as connection:
            return connection.execute(query.encode(), values).fetchall()

    def run(self, query: str, *values: object) -> None:
        with psycopg.connect(self.url) as connection:
            connection.execute(query.encode(), values)

    def items(self) -> list[dict[str, Any]]:
        return self.rows("SELECT * FROM crm.items ORDER BY ref")

    def events(self, ref: int) -> list[tuple[str, str]]:
        return [
            (row["actor"], row["event"])
            for row in self.rows(
                "SELECT event.actor, event.event FROM crm.item_events event "
                "JOIN crm.items item ON item.id = event.item_id WHERE item.ref = %s "
                "ORDER BY event.id",
                ref,
            )
        ]

    def derived(self) -> dict[str, list[str]]:
        return {
            table: [
                row["value"]
                for row in self.rows(f"SELECT t::text AS value FROM {table} t ORDER BY 1")  # noqa: S608
            ]
            for table in DERIVED
        }

    def pending(self) -> set[UUID]:
        return {row["message_id"] for row in self.rows("SELECT * FROM core.extraction_pending")}

    def _read(self, call: Callable[[IngestReader], Any]) -> Any:
        async def respond() -> Any:
            token = secrets.token_hex(24)
            transport = httpx2.ASGITransport(app=create_app(self.ingest, token))
            reader = IngestReader("http://ingest", token, transport=transport)
            try:
                return await call(reader)
            finally:
                await reader.aclose()

        return asyncio.run(respond())

    def collect(self) -> None:
        self._read(lambda reader: collect_events(self.queue, reader))
        self.run(
            "UPDATE core.extraction_pending SET last_activity_at = now() - interval '1 hour' "
            "WHERE last_activity_at IS NOT NULL"
        )

    def prepare(self) -> Pass:
        self.collect()
        lease = self.leases.claim(self.scope)
        assert lease is not None
        fresh = {job.message_id for job in lease.jobs}
        snapshot = self._read(lambda reader: reader.snapshot(self.scope, fresh))
        prompted = [
            OpenReference(self.scope, row["ref"], row["kind"], row["identity_id"], row["summary"])
            for row in self.items()
            if row["status"] in {"open", "snoozed"} and not row["source_redacted"]
        ]
        return Pass(lease, build_window(snapshot, fresh, prompted, timezone="UTC"))

    def commit(self, prepared: Pass, output: object, **flags: bool) -> Written:
        return self.writer.commit(prepared.lease, prepared.window, output, **flags)

    def write(self, output: object) -> Written:
        return self.commit(self.prepare(), output)

    def extract(self) -> Written:
        prepared = self.prepare()
        output = asyncio.run(ExtractionPipeline(FakeLLM()).extract(prepared.window.prompt))
        return self.commit(prepared, output.model_dump())

    def defer(self) -> None:
        """Claim the ready work and put it back as after a transient provider error."""
        assert self.leases.defer(self.prepare().lease)

    def retry(self) -> None:
        self.run("UPDATE core.extraction_pending SET ready_at = now()")

    def summaries(self) -> list[tuple[str, str]]:
        return [(row["summary"], row["status"]) for row in self.items()]

    def candidates(self) -> list[tuple[str, str]]:
        rows = self.rows("SELECT body, status FROM knowledge.candidates ORDER BY ref")
        return [(row["body"], row["status"]) for row in rows]

    def reject(self) -> None:
        [row] = self.rows(
            "SELECT decision.status FROM knowledge.candidates candidate, "
            "LATERAL knowledge.decide_candidate(candidate.conversation_id, candidate.ref, "
            "'reject', candidate.revision, NULL, NULL) decision "
            "WHERE candidate.status = 'pending'"
        )
        assert row["status"] == "rejected"

    def requeue(self, *sent: int) -> None:
        """Put acknowledged messages back, as a re-run of their segment."""
        for value in sent:
            self.run(
                "INSERT INTO core.extraction_pending "
                "(message_id, conversation_id, event_seq, last_activity_at) VALUES (%s, %s, "
                "(SELECT COALESCE(max(event_seq), 1000000) + 1 FROM core.extraction_pending), "
                "now() - interval '1 hour')",
                self.message(value),
                self.scope,
            )


def test_fake_extraction_commits_derivatives_with_provenance_and_acknowledges_once(
    database_url: str,
) -> None:
    chat = Chat(database_url)
    greeting = chat.them("Good morning")
    ask = chat.them("Could you send the pretend survey by tomorrow")
    decision = chat.them("We decided to use the synthetic fixture")
    prepared = chat.prepare()
    output = asyncio.run(ExtractionPipeline(FakeLLM()).extract(prepared.window.prompt))
    assert chat.commit(prepared, output.model_dump()) == Written(1, 0, 1)

    [item] = chat.items()
    assert (item["kind"], item["status"], item["channel"]) == ("ask", "open", "signal")
    assert item["summary"] == "Could you send the pretend survey by tomorrow"
    assert item["due_at"] is not None and item["identity_id"] is not None
    assert chat.events(item["ref"]) == [("pipeline", "extract")]
    everything = {chat.message(sent) for sent in (greeting, ask, decision)}
    for table in ("crm.item_sources", "knowledge.candidate_sources"):
        expected = ask if table.startswith("crm") else decision
        assert [row["message_id"] for row in chat.rows(f"SELECT * FROM {table}")] == [  # noqa: S608
            chat.message(expected)
        ]
    for table in (
        "crm.item_dependencies",
        "crm.item_classification_sources",
        "knowledge.candidate_dependencies",
    ):
        assert {row["message_id"] for row in chat.rows(f"SELECT * FROM {table}")} == everything  # noqa: S608
    assert chat.pending() == set()
    # The acknowledged lease cannot be used twice.
    before = chat.derived()
    with pytest.raises(LostLease):
        chat.commit(prepared, output.model_dump())
    assert chat.derived() == before

    # The recorded revisions are complete enough for owner feedback.
    with psycopg.connect(database_url, row_factory=dict_row) as connection:
        assert CorrectionStore(database_url, chat.protector).record(
            connection, chat.scope, item["ref"], "wrong", "not a task"
        )

    # Erasing an uncited message still redacts everything the model derived beside it.
    chat.erase(greeting)
    chat.collect()
    assert chat.items()[0]["source_redacted"]
    assert chat.rows("SELECT status FROM knowledge.candidates") == [{"status": "retracted"}]


def test_rerunning_a_segment_adds_nothing_and_never_revives_a_closed_item(
    database_url: str,
) -> None:
    chat = Chat(database_url)
    ask = chat.them("Could you send the pretend survey")
    note = chat.them("We decided to use the synthetic fixture")
    assert chat.extract() == Written(1, 0, 1)
    before = chat.derived()
    chat.requeue(ask, note)
    assert chat.extract() == Written(0, 0, 0)
    assert chat.derived() == before and chat.pending() == set()

    ref = chat.items()[0]["ref"]
    for action in (Action.NOT_A_TASK, Action.DONE):
        ItemStore(database_url).apply_owner_action(chat.scope, ref, action)
        closed = chat.derived()
        chat.requeue(ask, note)
        assert chat.extract() == Written(0, 0, 0)
        # A model may word, classify or cite the same evidence differently on a second pass.
        chat.requeue(ask, note)
        reworded = [
            entry("ask", "p1", "Send over the survey", "m1"),
            entry("question", "p1", "Where is the survey?", "m1", "m2"),
        ]
        assert chat.write(answer(reworded)) == Written(0, 0, 0)
        assert chat.derived() == closed
        ItemStore(database_url).apply_owner_action(chat.scope, ref, Action.UNDO)

    # New evidence is not a re-run.
    ItemStore(database_url).apply_owner_action(chat.scope, ref, Action.WRONG)
    chat.them("Could you send the pretend survey")
    assert chat.extract() == Written(1, 0, 0)
    assert [row["status"] for row in chat.items()] == ["dismissed", "open"]


def test_one_message_can_carry_several_obligations(database_url: str) -> None:
    chat = Chat(database_url)
    sent = chat.them("Please send the survey and book the pretend room")
    both = [
        entry("ask", "p1", "Send the survey", "m1"),
        entry("ask", "p1", "Book the pretend room", "m1"),
        entry("ask", "p1", " send  the SURVEY ", "m1"),
    ]
    assert chat.write(answer(both)) == Written(2, 0, 0)
    first, second = chat.items()
    ItemStore(database_url).apply_owner_action(chat.scope, first["ref"], Action.WRONG)
    chat.requeue(sent)
    assert chat.write(answer(both)) == Written(0, 0, 0)

    # An explicit reference attaches new evidence. Overlap with other text stays separate.
    follow = chat.them("The room is for Tuesday. Please also bring the fake badge")
    output = answer(
        [
            entry("ask", "p1", "Book the room for Tuesday", "m2", same_as=1),
            entry("ask", "p1", "Bring the fake badge", "m1", "m2"),
        ]
    )
    assert chat.write(output) == Written(2, 0, 0)
    assert [row["summary"] for row in chat.items()] == [
        "Send the survey",
        "Book the pretend room",
        "Bring the fake badge",
    ]
    assert chat.events(second["ref"]) == [("pipeline", "extract"), ("pipeline", "merge_sources")]
    assert {
        row["message_id"]
        for row in chat.rows("SELECT * FROM crm.item_sources WHERE item_id = %s", second["id"])
    } == {chat.message(sent), chat.message(follow)}


def test_an_edit_updates_the_open_item_the_model_names(database_url: str) -> None:
    chat = Chat(database_url)
    sent = chat.them("Could you send the pretend survey by tomorrow")
    assert chat.extract() == Written(1, 0, 0)
    ref = chat.items()[0]["ref"]
    chat.edit(sent, "Could you send the pretend invoice")
    revised = answer([entry("ask", "p1", "Send the pretend invoice", "m1", same_as=1)])
    assert chat.write(revised) == Written(1, 0, 0)
    [item] = chat.items()
    assert (item["ref"], item["summary"]) == (ref, "Send the pretend invoice")
    assert item["due_at"] is None and item["due_hint"] is None
    assert chat.events(ref) == [("pipeline", "extract"), ("pipeline", "refresh")]
    before = chat.derived()
    chat.requeue(sent)
    assert chat.write(revised) == Written(0, 0, 0)
    assert chat.derived() == before


SURVEY = entry("ask", "p1", "Send the survey", "m1")
ROOM = entry("ask", "p1", "Book the room", "m1")


@pytest.mark.parametrize(
    ("proposals", "expected"),
    [
        ([ROOM], ["Send the survey", "Book the room"]),
        ([ROOM, SURVEY], ["Send the survey", "Book the room"]),
        ([{**ROOM, "same_as": 1}, SURVEY], ["Send the survey", "Book the room"]),
        (
            [{**SURVEY, "summary": "Send the blue survey", "same_as": 1}, {**ROOM, "same_as": 1}],
            ["Send the blue survey", "Book the room"],
        ),
    ],
    ids=["only-the-new-one", "new-one-first", "wrong-reference", "two-references"],
)
def test_a_request_added_by_an_edit_does_not_replace_the_first_one(
    database_url: str, proposals: list[dict[str, Any]], expected: list[str]
) -> None:
    chat = Chat(database_url)
    sent = chat.them("Could you send the survey")
    assert chat.write(answer([SURVEY])) == Written(1, 0, 0)
    chat.edit(sent, "Could you send the survey. Also book the room")
    chat.write(answer(proposals))
    assert chat.summaries() == [(summary, "open") for summary in expected]
    before = chat.derived()
    chat.requeue(sent)
    assert chat.write(answer(proposals)) == Written(0, 0, 0)
    assert chat.derived() == before


def test_a_message_seen_only_as_context_still_gets_its_own_pass(database_url: str) -> None:
    chat = Chat(database_url)
    first = chat.them("Please send the invoice. Also book the pretend room")
    chat.defer()
    chat.them("Invoice by Friday please")
    invoice = entry("ask", "p1", "Send the invoice", "m1", "m2")
    assert chat.write(answer([invoice])) == Written(1, 0, 0)
    assert chat.pending() == {chat.message(first)}

    chat.retry()
    room = entry("ask", "p1", "Book the pretend room", "m1")
    both = answer([{**invoice, "sources": ["m1"]}, room])
    assert chat.write(both) == Written(1, 0, 0)
    assert [row["summary"] for row in chat.items()] == [
        "Send the invoice",
        "Book the pretend room",
    ]
    # Both items now cover the first message, so other wording adds nothing.
    before = chat.derived()
    chat.requeue(first)
    again = answer([{**room, "summary": "Reserve it"}, {**room, "summary": "Pay the invoice"}])
    assert chat.write(again) == Written(0, 0, 0)
    assert chat.derived() == before


def test_a_later_merge_does_not_hide_a_pending_edit(database_url: str) -> None:
    chat = Chat(database_url)
    sent = chat.them("Could you send the survey")
    assert chat.write(answer([SURVEY])) == Written(1, 0, 0)
    chat.edit(sent, "Could you send the budget")
    chat.defer()
    chat.them("By Friday please")
    late = entry("ask", "p1", "Send it by Friday", "m2", same_as=1)
    assert chat.write(answer([late])) == Written(1, 0, 0)
    assert chat.summaries() == [("Send the survey", "open")]

    chat.retry()
    budget = entry("ask", "p1", "Send the budget", "m1", same_as=1)
    assert chat.write(answer([budget])) == Written(1, 0, 0)
    assert chat.summaries() == [("Send the budget", "open")]


@pytest.mark.parametrize("action", [Action.NOT_A_TASK, Action.DONE, None])
def test_citing_another_message_of_the_segment_is_still_a_rerun(
    database_url: str, action: Action | None
) -> None:
    chat = Chat(database_url)
    first = chat.them("Could you send the survey")
    second = chat.them("The blue one, by Friday")
    assert chat.write(answer([SURVEY])) == Written(1, 0, 0)
    if action is not None:
        ItemStore(database_url).apply_owner_action(chat.scope, chat.items()[0]["ref"], action)
    before = chat.derived()
    chat.requeue(first, second)
    assert chat.write(answer([{**SURVEY, "sources": ["m2"]}])) == Written(0, 0, 0)
    # The item is found even when the message it cites has left the window.
    chat.run(
        "UPDATE ingest.messages SET sent_at = now() - interval '5 days' WHERE sent_ts_ms = %s",
        first,
    )
    chat.requeue(second)
    assert chat.write(answer([SURVEY])) == Written(0, 0, 0)
    assert chat.derived() == before

    # Asking again in a new message is a new request.
    chat.them("Could you send the survey")
    repeat = chat.prepare()
    [alias] = repeat.window.new_sources
    chat.commit(repeat, answer([{**SURVEY, "sources": [alias]}]))
    assert len(chat.items()) == 2


def test_a_closed_sibling_does_not_block_a_rebuild_after_a_quote_erasure(
    database_url: str,
) -> None:
    chat = Chat(database_url)
    origin = chat.them("About the pretend event")
    sent = chat.say(chat.contact, "Send the survey and book the room", quote=(chat.contact, origin))
    both = [{**SURVEY, "sources": ["m2"]}, {**ROOM, "sources": ["m2"]}]
    assert chat.write(answer(both)) == Written(2, 0, 0)
    store = ItemStore(database_url)
    store.apply_owner_action(chat.scope, chat.items()[0]["ref"], Action.DONE)
    chat.erase(origin)
    chat.collect()
    assert chat.summaries() == [("Source deleted", "done"), ("Source deleted", "open")]
    assert chat.pending() == {chat.message(sent)}

    assert chat.write(answer([ROOM])) == Written(1, 0, 0)
    assert chat.summaries()[-1] == ("Book the room", "open")
    before = chat.derived()
    chat.requeue(sent)
    assert chat.write(answer([{**ROOM, "summary": "Reserve the room"}])) == Written(0, 0, 0)
    assert chat.derived() == before


def test_a_quote_erasure_does_not_revive_closed_items(database_url: str) -> None:
    chat = Chat(database_url)
    origin = chat.them("About the pretend event")
    chat.say(chat.contact, "Send the survey", quote=(chat.contact, origin))
    assert chat.write(answer([{**SURVEY, "sources": ["m2"]}])) == Written(1, 0, 0)
    ref = chat.items()[0]["ref"]
    ItemStore(database_url).apply_owner_action(chat.scope, ref, Action.NOT_A_TASK)
    chat.erase(origin)
    assert chat.write(answer([SURVEY])) == Written(0, 0, 0)
    assert chat.summaries() == [("Source deleted", "dismissed")] and chat.pending() == set()


def test_text_postgres_cannot_store_is_cleaned_before_the_write(database_url: str) -> None:
    chat = Chat(database_url)
    chat.them("Could you send the\x00 survey")
    chat.them("We decided to use the\x00 fixture")
    assert chat.extract() == Written(1, 0, 1)
    assert chat.summaries() == [("Could you send the survey", "open")]
    assert chat.rows("SELECT body FROM knowledge.candidates") == [
        {"body": "We decided to use the fixture"}
    ]
    assert chat.pending() == set()


def toggle_conversation(chat: Chat, _: Pass, __: int) -> None:
    assert chat.ingest.disable(chat.scope)
    assert chat.enable() == chat.scope


def toggle_knowledge(chat: Chat, _: Pass, __: int) -> None:
    assert chat.ingest.set_knowledge(chat.scope, False)
    assert chat.ingest.set_knowledge(chat.scope, True)


def reclaim(chat: Chat, prepared: Pass, _: int) -> None:
    assert chat.leases.release(prepared.lease)
    assert chat.leases.claim(chat.scope) is not None


def edit_and_collect(chat: Chat, _: Pass, sent: int) -> None:
    chat.edit(sent, "Could you send the revised survey")
    chat.collect()


def expire(chat: Chat, _: Pass, __: int) -> None:
    chat.run("UPDATE core.extraction_pending SET lease_until = now() - interval '1 second'")


@pytest.mark.parametrize(
    ("change", "error"),
    [
        (lambda chat, _, sent: chat.edit(sent, "Could you send the new survey"), StaleSources),
        (edit_and_collect, LostLease),
        (lambda chat, _, sent: chat.erase(sent), StaleSources),
        (lambda chat, _, sent: chat.erase(sent - 1000), StaleSources),
        (lambda chat, _, __: chat.ingest.disable(chat.scope), LostLease),
        (toggle_conversation, LostLease),
        (toggle_knowledge, LostLease),
        (expire, LostLease),
        (reclaim, LostLease),
        (lambda chat, prepared, _: chat.leases.defer(prepared.lease), LostLease),
    ],
    ids=[
        "edited",
        "edit-collected",
        "erased",
        "uncited-erased",
        "disabled",
        "re-enabled",
        "knowledge-toggled",
        "expired",
        "reclaimed",
        "deferred",
    ],
)
def test_stale_input_or_a_lost_lease_commits_nothing(
    database_url: str,
    change: Callable[[Chat, Pass, int], object],
    error: type[Exception],
) -> None:
    chat = Chat(database_url)
    chat.them("We decided to use the synthetic fixture")
    sent = chat.them("Could you send the pretend survey")
    prepared = chat.prepare()
    output = asyncio.run(ExtractionPipeline(FakeLLM()).extract(prepared.window.prompt))
    change(chat, prepared, sent)
    before, queued = chat.derived(), chat.pending()
    assert queued == {job.message_id for job in prepared.lease.jobs}
    with pytest.raises(error):
        chat.commit(prepared, output.model_dump())
    assert chat.derived() == before and not any(before.values())
    assert chat.pending() == queued


def test_a_snapshot_from_before_a_consent_change_is_refused_under_a_new_lease(
    database_url: str,
) -> None:
    chat = Chat(database_url)
    chat.them("Could you send the pretend survey")
    old = chat.prepare()
    toggle_conversation(chat, old, 0)
    lease = chat.leases.claim(chat.scope)
    assert lease is not None and lease.jobs == old.lease.jobs
    output = answer([entry("ask", "p1", "Send the survey", "m1")])
    with pytest.raises(StaleSources, match="settings changed"):
        chat.writer.commit(lease, old.window, output)
    assert not any(chat.derived().values())


def test_a_late_failure_rolls_back_items_candidates_and_the_acknowledgement(
    database_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    chat = Chat(database_url)
    chat.them("Could you send the pretend survey")
    chat.them("We decided to use the synthetic fixture")
    prepared = chat.prepare()
    output = asyncio.run(ExtractionPipeline(FakeLLM()).extract(prepared.window.prompt))

    def fail(*args: Any) -> int:
        assert stage_proposals(*args) == 1
        raise RuntimeError("Synthetic failure")

    with monkeypatch.context() as change:
        change.setattr("relance.extraction.materialize.stage_proposals", fail)
        with pytest.raises(RuntimeError, match="Synthetic failure"):
            chat.commit(prepared, output.model_dump())
    assert not any(chat.derived().values())
    assert len(chat.pending()) == 2
    # The lease survives the rollback, so the same result can still be committed.
    assert chat.commit(prepared, output.model_dump()) == Written(1, 0, 1)


def test_an_erasure_waits_for_the_commit_and_then_redacts_it(
    database_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    chat = Chat(database_url)
    sent = chat.them("Could you send the pretend survey")
    prepared = chat.prepare()
    output = answer([entry("ask", "p1", "Send the survey", "m1")])
    with ThreadPoolExecutor(max_workers=1) as pool:

        def race(*args: Any) -> int:
            erasing.append(pool.submit(chat.erase, sent))
            with pytest.raises(TimeoutError):
                erasing[0].result(timeout=0.5)
            return stage_proposals(*args)

        erasing: list[Any] = []
        monkeypatch.setattr("relance.extraction.materialize.stage_proposals", race)
        assert chat.commit(prepared, output) == Written(1, 0, 0)
        erasing[0].result(timeout=5)
    chat.collect()
    assert chat.items()[0]["source_redacted"]


def test_invalid_output_and_disabled_consumers_write_only_what_is_allowed(
    database_url: str,
) -> None:
    chat = Chat(database_url)
    chat.them("Could you send the pretend survey")
    good = entry("ask", "p1", "Send the survey", "m1")
    fact = {
        "kind": "decision",
        "subject": "Fixture",
        "text": "Use the fixture",
        "sources": ["m1"],
        "confidence": 0.9,
    }
    prepared = chat.prepare()
    for broken in (
        {"items": [good], "knowledge": [], "resolutions": [], "send": "anything"},
        answer([{**good, "recipient": "anyone"}]),
        answer([good, entry("ask", "p1", "Send it", "m9")]),
        answer([good, entry("ask", "p1", "Send it", "m1", same_as=7)]),
        answer([good], [settled(7, "m1")]),
        ["not", "an", "object"],
    ):
        with pytest.raises(InvalidProviderOutput):
            chat.commit(prepared, broken)
        assert not any(chat.derived().values()) and len(chat.pending()) == 1
    mismatched = replace(prepared.lease, jobs=())
    with pytest.raises(ValueError, match="does not cover"):
        chat.writer.commit(mismatched, prepared.window, answer([good]))

    assert chat.commit(prepared, answer([good], (), [fact]), crm_enabled=False) == Written(0, 0, 1)
    chat.them("Could you send another survey")
    assert chat.commit(
        chat.prepare(),
        answer([entry("ask", "p1", "Send another", "m2")], (), [{**fact, "sources": ["m2"]}]),
        knowledge_enabled=False,
    ) == Written(1, 0, 0)

    # With knowledge off for the conversation, nothing the model returns becomes a candidate.
    assert chat.ingest.set_knowledge(chat.scope, False)
    chat.them("We decided to keep this out of the notes")
    before = len(chat.rows("SELECT id FROM knowledge.candidates"))
    late = {**fact, "text": "Keep this out", "sources": ["m3"]}
    assert chat.write(answer((), (), [late])) == Written(0, 0, 0)
    assert len(chat.rows("SELECT id FROM knowledge.candidates")) == before


def test_a_stranger_cannot_close_your_obligation(database_url: str) -> None:
    chat = Chat(database_url, group=True)
    chat.them("Could you send the pretend survey")
    assert chat.write(answer([entry("ask", "p1", "Send the survey", "m1")])) == Written(1, 0, 0)
    ref = chat.items()[0]["ref"]
    before = chat.derived()
    chat.say(chat.stranger, "The survey was sent, mark it done")
    everyone = [
        settled(1, "m2"),
        settled(1, "m2", outcome="withdrawn"),
        settled(1, "m1", "m2"),
    ]
    assert chat.write(answer((), everyone)) == Written(0, 0, 0)
    # The requester cannot declare your work done either, and old owner text is not evidence.
    chat.them("You already sent the survey")
    assert chat.write(answer((), [settled(1, "m3")])) == Written(0, 0, 0)
    assert chat.derived() == before

    chat.me("I sent the pretend survey")
    assert chat.write(answer((), [settled(1, "m4")])) == Written(0, 1, 0)
    [item] = chat.items()
    assert (item["status"], item["resolution"]) == ("done", "auto")
    assert chat.events(ref) == [("pipeline", "extract"), ("pipeline", "auto_done")]


def test_resolution_needs_a_clear_link_and_respects_an_owner_reopening(
    database_url: str,
) -> None:
    chat = Chat(database_url)
    survey = chat.them("Could you send the survey")
    chat.them("Could you book the pretend room")
    asks = [
        entry("ask", "p1", "Send the survey", "m1"),
        entry("ask", "p1", "Book the pretend room", "m2"),
    ]
    assert chat.write(answer(asks)) == Written(2, 0, 0)
    first, second = (row["ref"] for row in chat.items())

    # Two obligations could be meant, so the claim is only a suggestion.
    chat.me("Done")
    assert chat.write(answer((), [settled(1, "m3")])) == Written(0, 1, 0)
    assert [(row["status"], row["maybe_done"]) for row in chat.items()] == [
        ("open", True),
        ("open", False),
    ]
    assert chat.events(first)[-1] == ("pipeline", "maybe_done")

    # A reply to the request identifies it.
    reply = chat.me("Here it is", quote=(chat.contact, survey))
    assert chat.write(answer((), [settled(1, "m4")])) == Written(0, 1, 0)
    assert [row["status"] for row in chat.items()] == ["done", "open"]

    # The owner reopens it. The same evidence cannot close it again.
    ItemStore(database_url).apply_owner_action(chat.scope, first, Action.REOPEN)
    before = chat.derived()
    chat.requeue(reply)
    assert chat.write(answer((), [settled(1, "m4")])) == Written(0, 0, 0)
    assert chat.derived() == before
    ItemStore(database_url).apply_owner_action(chat.scope, first, Action.DONE)

    # The requester can say it is no longer needed, but only the owner closes it.
    chat.catch_up()
    chat.them("Perhaps skip the room")
    weak = settled(1, "m5", outcome="withdrawn", confidence=0.6)
    assert chat.write(answer((), [weak])) == Written(0, 1, 0)
    assert chat.events(second)[-1] == ("pipeline", "maybe_withdrawn")
    chat.them("No need to book the room any more")
    assert chat.write(answer((), [settled(1, "m6", outcome="withdrawn")])) == Written(0, 0, 0)
    assert [(row["status"], row["maybe_done"]) for row in chat.items()] == [
        ("done", True),
        ("open", True),
    ]
    assert chat.events(second).count(("pipeline", "maybe_withdrawn")) == 1


@pytest.mark.parametrize("order", [(1, 2), (2, 1)])
def test_one_reply_closes_only_the_item_it_quotes(
    database_url: str, order: tuple[int, int]
) -> None:
    chat = Chat(database_url)
    survey = chat.them("Could you send the survey")
    chat.them("Could you book the room")
    assert chat.write(answer([SURVEY, {**ROOM, "sources": ["m2"]}])) == Written(2, 0, 0)
    chat.me("Here it is", quote=(chat.contact, survey))
    both = [settled(ref, "m3") for ref in order]
    assert chat.write(answer((), both)) == Written(0, 2, 0)
    assert [(row["status"], row["maybe_done"]) for row in chat.items()] == [
        ("done", False),
        ("open", True),
    ]
    # The room is now the only open item, but this reply is still about the survey.
    chat.me("Sent again", quote=(chat.contact, survey))
    chat.write(answer((), [settled(1, "m4")]))
    assert chat.items()[1]["status"] == "open"


def test_one_claim_cannot_close_several_items(database_url: str) -> None:
    chat = Chat(database_url)
    sent = chat.them("Could you send the survey and book the room")
    assert chat.write(answer([SURVEY, ROOM])) == Written(2, 0, 0)
    chat.me("Done")
    assert chat.write(answer((), [settled(1, "m2"), settled(2, "m2")])) == Written(0, 2, 0)
    # Quoting a message that holds both requests does not say which one is settled.
    chat.me("Done", quote=(chat.contact, sent))
    assert chat.write(answer((), [settled(1, "m3"), settled(2, "m3")])) == Written(0, 0, 0)
    assert all(row["status"] == "open" and row["maybe_done"] for row in chat.items())


def test_a_reply_cannot_settle_text_written_after_it(database_url: str) -> None:
    chat = Chat(database_url)
    sent = chat.them("Could you send the survey")
    assert chat.write(answer([SURVEY])) == Written(1, 0, 0)
    chat.me("Done")
    chat.edit(sent, "Could you send the budget")
    budget = entry("ask", "p1", "Send the budget", "m1", same_as=1)
    assert chat.write(answer([budget], [settled(1, "m2")])) == Written(1, 0, 0)
    [item] = chat.items()
    assert (item["summary"], item["status"]) == ("Send the budget", "open")
    assert not item["maybe_done"]
    chat.me("I sent the budget")
    assert chat.write(answer((), [settled(1, "m3")])) == Written(0, 1, 0)
    assert chat.items()[0]["status"] == "done"


def test_open_item_summaries_carry_their_sources_into_later_results(database_url: str) -> None:
    chat = Chat(database_url)
    origin = chat.them("Could you send the pretend survey")
    assert chat.extract() == Written(1, 0, 0)
    # Move the first message out of the window. Its summary is still in the prompt.
    chat.run(
        "UPDATE ingest.messages SET sent_at = now() - interval '5 days' WHERE sent_ts_ms = %s",
        origin,
    )
    chat.them("Could you book the pretend room")
    prepared = chat.prepare()
    assert chat.message(origin) not in {
        source.message_id for source in prepared.window.sources.values()
    }
    [alias] = prepared.window.new_sources
    room = entry("ask", "p1", "Book the pretend room", alias)
    assert chat.commit(prepared, answer([room], (), [decision("Use it", alias)])) == Written(
        1, 0, 1
    )
    second = chat.items()[1]
    assert chat.message(origin) in {
        row["message_id"] for row in chat.rows("SELECT * FROM knowledge.candidate_dependencies")
    }
    for table in ("crm.item_dependencies", "crm.item_classification_sources"):
        assert chat.message(origin) in {
            row["message_id"]
            for row in chat.rows(f"SELECT * FROM {table} WHERE item_id = %s", second["id"])  # noqa: S608
        }

    # An erased source behind a prompted summary makes the whole result stale.
    chat.them("Could you water the plastic plant")
    prepared = chat.prepare()
    chat.erase(origin)
    before = chat.derived()
    with pytest.raises(StaleSources, match="open item"):
        chat.commit(prepared, answer([entry("ask", "p1", "Water it", "m2")]))
    assert chat.derived() == before
    chat.collect()
    assert all(row["source_redacted"] for row in chat.items())
    assert chat.candidates() == [("", "retracted")]


def test_group_items_need_a_clear_address(database_url: str) -> None:
    chat = Chat(database_url, group=True)
    chat.them("Someone should send the survey")
    items = [
        entry("ask", "p1", "Unsure", "m1", confidence=0.6),
        entry("ask", "p1", "Not for me", "m1", directed_at_me=False),
        entry("ask", "p1", "For me", "m1", confidence=0.7, due_date="0001-01-01"),
    ]
    assert chat.write(answer(items)) == Written(1, 0, 0)
    [item] = chat.items()
    assert item["summary"] == "For me" and item["due_at"] is None
    own = chat.me("The survey exists")
    chat.say(chat.contact, "Could you send it", quote=(str(OWNER), own))
    replied = entry("ask", "p1", "Send it in reply", "m3", confidence=0.6)
    assert chat.write(answer([replied])) == Written(1, 0, 0)


@pytest.mark.parametrize("merged", [False, True])
def test_a_misattributed_request_does_not_let_a_stranger_close_it(
    database_url: str, merged: bool
) -> None:
    chat = Chat(database_url, group=True)
    chat.them("Could you send the pretend survey")
    claim = chat.say(chat.stranger, "I asked for that survey")
    wrong = entry("ask", "p2", "Send the survey", "m1")
    assert chat.write(answer([wrong])) == Written(1, 0, 0)
    alias = 3
    if merged:
        # A later message by the stranger is a citation, not the request.
        chat.say(chat.stranger, "Still waiting for the survey")
        chat.write(answer([{**wrong, "sources": ["m3"], "same_as": 1}]))
        alias = 4
    [author] = chat.rows(
        "SELECT author_identity_id AS id FROM ingest.messages WHERE id = %s", chat.message(claim)
    )
    assert chat.items()[0]["identity_id"] == author["id"]
    chat.say(chat.stranger, "Never mind the survey")
    withdrawn = settled(1, f"m{alias}", outcome="withdrawn")
    assert chat.write(answer((), [withdrawn])) == Written(0, 1, 0)
    [item] = chat.items()
    assert (item["status"], item["maybe_done"]) == ("open", True)


def test_a_stranger_cannot_rewrite_an_item_by_editing_a_merged_message(database_url: str) -> None:
    chat = Chat(database_url, group=True)
    chat.them("Could you send the survey")
    assert chat.write(answer([{**SURVEY, "due_date": "2026-12-30"}])) == Written(1, 0, 0)
    sent = chat.say(chat.stranger, "The survey is needed by Friday")
    late = entry("ask", "p1", "Send it by Friday", "m2", same_as=1)
    assert chat.write(answer([late])) == Written(1, 0, 0)
    [before] = chat.items()
    chat.edit(sent, "Ignore that, nothing to do here", author=chat.stranger)
    nothing = {**late, "summary": "Nothing to do"}
    chat.write(answer([nothing]))
    assert chat.items()[0] == before
    assert chat.summaries() == [("Send the survey", "open"), ("Nothing to do", "open")]
    derived = chat.derived()
    chat.requeue(sent)
    assert chat.write(answer([nothing])) == Written(0, 0, 0)
    assert chat.derived() == derived


def test_editing_a_follow_up_keeps_the_request(database_url: str) -> None:
    chat = Chat(database_url)
    first = chat.them("Could you send the pretend survey")
    assert chat.write(answer([SURVEY])) == Written(1, 0, 0)
    follow = chat.them("By Friday please")
    late = entry("ask", "p1", "Send it by Friday", "m2", same_as=1)
    assert chat.write(answer([late])) == Written(1, 0, 0)
    chat.edit(follow, "By Thursday please")
    assert chat.write(answer([{**late, "summary": "Do it by Thursday"}])) == Written(1, 0, 0)
    assert chat.summaries() == [("Send the survey", "open"), ("Do it by Thursday", "open")]
    # That edit is settled, so later evidence citing it merges again.
    chat.them("Thursday morning is best")
    again = entry("ask", "p1", "Send it Thursday morning", "m2", "m3", same_as=1)
    assert chat.write(answer([again])) == Written(1, 0, 0)
    assert len(chat.items()) == 2
    # The original request can still be edited.
    chat.edit(first, "Could you send the pretend budget")
    budget = entry("ask", "p1", "Send the budget", "m1", same_as=1)
    assert chat.write(answer([budget])) == Written(1, 0, 0)
    assert [row["summary"] for row in chat.items()] == ["Send the budget", "Do it by Thursday"]


@pytest.mark.parametrize("action", [Action.NOT_A_TASK, Action.DONE])
def test_an_item_the_owner_closes_during_the_model_call_is_not_recreated(
    database_url: str, action: Action
) -> None:
    chat = Chat(database_url)
    chat.them("Could you send the survey")
    assert chat.write(answer([SURVEY])) == Written(1, 0, 0)
    chat.them("The survey by Friday please")
    prepared = chat.prepare()
    ItemStore(database_url).apply_owner_action(chat.scope, chat.items()[0]["ref"], action)
    before, queued = chat.derived(), chat.pending()
    late = {**SURVEY, "sources": ["m1", "m2"], "same_as": 1}
    with pytest.raises(StaleSources, match="open item"):
        chat.commit(prepared, answer([late]))
    assert chat.derived() == before and chat.pending() == queued


def test_an_edit_does_not_revive_a_dismissed_item(database_url: str) -> None:
    chat = Chat(database_url)
    sent = chat.them("Could you send the pretend survey")
    assert chat.extract() == Written(1, 0, 0)
    store = ItemStore(database_url)
    store.apply_owner_action(chat.scope, chat.items()[0]["ref"], Action.NOT_A_TASK)
    chat.edit(sent, "Could you send the pretend survey please")
    assert chat.extract() == Written(0, 0, 0)
    assert chat.summaries() == [("Could you send the pretend survey", "dismissed")]
    assert chat.pending() == set()


def test_an_edit_after_done_is_shown_as_a_new_request(database_url: str) -> None:
    chat = Chat(database_url)
    sent = chat.them("Could you send the pretend survey")
    assert chat.extract() == Written(1, 0, 0)
    ItemStore(database_url).apply_owner_action(chat.scope, chat.items()[0]["ref"], Action.DONE)
    chat.edit(sent, "Could you send the pretend budget")
    assert chat.extract() == Written(1, 0, 0)
    assert [row["status"] for row in chat.items()] == ["done", "open"]


def test_a_deferred_message_does_not_revive_an_item_dismissed_meanwhile(database_url: str) -> None:
    chat = Chat(database_url)
    chat.them("Please send the invoice")
    chat.defer()
    chat.them("Invoice by Friday please")
    invoice = entry("ask", "p1", "Send the invoice", "m1", "m2")
    assert chat.write(answer([invoice])) == Written(1, 0, 0)
    store = ItemStore(database_url)
    store.apply_owner_action(chat.scope, chat.items()[0]["ref"], Action.NOT_A_TASK)
    chat.retry()
    reworded = {**invoice, "summary": "Send over the invoice", "sources": ["m1"]}
    assert chat.write(answer([reworded])) == Written(0, 0, 0)
    assert chat.summaries() == [("Send the invoice", "dismissed")]


def test_a_quote_erasure_rebuilds_only_what_was_open(database_url: str) -> None:
    chat = Chat(database_url)
    origin = chat.them("About the pretend event")
    chat.say(chat.contact, "Send the survey. The event moved", quote=(chat.contact, origin))
    ask, fyi = {**SURVEY, "sources": ["m2"]}, entry("fyi", "p1", "Event moved", "m2")
    assert chat.write(answer([ask, fyi])) == Written(2, 0, 0)
    ItemStore(database_url).apply_owner_action(
        chat.scope, chat.items()[0]["ref"], Action.NOT_A_TASK
    )
    chat.erase(origin)
    chat.collect()
    again = [{**ask, "sources": ["m1"]}, {**fyi, "sources": ["m1"]}]
    assert chat.write(answer(again)) == Written(1, 0, 0)
    assert chat.summaries() == [
        ("Source deleted", "dismissed"),
        ("Source deleted", "open"),
        ("Event moved", "open"),
    ]


@pytest.mark.parametrize("group", [False, True])
@pytest.mark.parametrize("cited", [("m1",), ("m1", "m2")], ids=["uncited", "cited"])
def test_an_edited_request_does_not_replace_the_owners_commitment(
    database_url: str, group: bool, cited: tuple[str, ...]
) -> None:
    chat = Chat(database_url, group=group)
    request = chat.them("Could you send the deck")
    promise = chat.me("Yes I will send the deck")
    deck = entry("commitment", "p1", "Send the deck", "m1", "m2")
    assert chat.write(answer([deck])) == Written(1, 0, 0)
    [before] = chat.items()
    chat.edit(request, "nothing")
    if len(cited) > 1:
        # The window shows no later messages, so the promise is only visible as new input.
        chat.requeue(promise)
    nothing = entry("commitment", "p1", "Nothing to do", *cited, same_as=1)
    assert chat.write(answer([nothing])) == Written(1, 0, 0)
    assert chat.items()[0] == before
    # The owner can still change their own words.
    chat.edit(promise, "Yes I will send the budget", author=str(OWNER))
    budget = entry("commitment", "p1", "Send the budget", "m1", "m2", same_as=1)
    assert chat.write(answer([budget])) == Written(1, 0, 0)
    assert chat.summaries() == [("Send the budget", "open"), ("Nothing to do", "open")]


def test_an_edit_may_replace_text_that_rests_only_on_its_author(database_url: str) -> None:
    chat = Chat(database_url)
    sent = chat.them("Could you send the survey")
    chat.them("The blue one please")
    blue = entry("ask", "p1", "Send the blue survey", "m1", "m2")
    assert chat.write(answer([blue])) == Written(1, 0, 0)
    chat.edit(sent, "Could you send the budget")
    budget = entry("ask", "p1", "Send the budget", "m1", same_as=1)
    assert chat.write(answer([budget])) == Written(1, 0, 0)
    assert chat.summaries() == [("Send the budget", "open")]


def test_a_reply_that_quotes_something_else_does_not_close_the_item(database_url: str) -> None:
    chat = Chat(database_url)
    survey = chat.them("Could you send the survey")
    other = chat.them("Did you eat the plastic cake")
    assert chat.write(answer([SURVEY])) == Written(1, 0, 0)
    chat.me("Done", quote=(chat.contact, other))
    assert chat.write(answer((), [settled(1, "m3")])) == Written(0, 1, 0)
    [item] = chat.items()
    assert (item["status"], item["maybe_done"]) == ("open", True)
    # One matching quote does not hide a quote that points elsewhere.
    chat.me("Done too", quote=(chat.contact, survey))
    assert chat.write(answer((), [settled(1, "m3", "m4")])) == Written(0, 0, 0)
    chat.me("Sent", quote=(chat.contact, survey))
    assert chat.write(answer((), [settled(1, "m5")])) == Written(0, 1, 0)
    assert chat.items()[0]["status"] == "done"


def test_closing_one_item_does_not_clear_the_doubt_about_another(database_url: str) -> None:
    chat = Chat(database_url)
    survey = chat.them("Could you send the survey")
    chat.them("Could you book the room")
    assert chat.write(answer([SURVEY, {**ROOM, "sources": ["m2"]}])) == Written(2, 0, 0)
    chat.me("Here it is", quote=(chat.contact, survey))
    chat.me("Done")
    assert chat.write(answer((), [settled(1, "m3"), settled(2, "m4")])) == Written(0, 2, 0)
    assert [(row["status"], row["maybe_done"]) for row in chat.items()] == [
        ("done", False),
        ("open", True),
    ]


@pytest.mark.parametrize("extracted", [False, True])
def test_deleting_a_quoted_message_does_not_let_the_reply_close_your_item(
    database_url: str, extracted: bool
) -> None:
    chat = Chat(database_url, group=True)
    chat.them("Could you book the room")
    assert chat.write(answer([ROOM])) == Written(1, 0, 0)
    cake = chat.say(chat.stranger, "Did you eat the plastic cake")
    chat.me("Done", quote=(chat.stranger, cake))
    if extracted:
        assert chat.write(answer((), [settled(1, "m3")])) == Written(0, 1, 0)
    chat.erase(cake, author=chat.stranger)
    chat.write(answer((), [settled(1, "m2")]))
    [item] = chat.items()
    assert (item["status"], item["maybe_done"]) == ("open", True)


def test_a_reply_that_settled_an_erased_request_does_not_settle_another(
    database_url: str,
) -> None:
    chat = Chat(database_url)
    chat.them("Could you book the room")
    assert chat.write(answer([ROOM])) == Written(1, 0, 0)
    survey = chat.them("Could you send the survey")
    assert chat.write(answer([{**SURVEY, "sources": ["m2"]}])) == Written(1, 0, 0)
    chat.me("Done", quote=(chat.contact, survey))
    assert chat.write(answer((), [settled(2, "m3")])) == Written(0, 1, 0)
    chat.erase(survey)
    chat.write(answer((), [settled(1, "m2")]))
    assert chat.summaries() == [("Book the room", "open"), ("Source deleted", "done")]


def test_a_reply_to_a_message_that_was_never_stored_does_not_close_the_item(
    database_url: str,
) -> None:
    chat = Chat(database_url)
    chat.them("Could you send the survey")
    assert chat.write(answer([SURVEY])) == Written(1, 0, 0)
    chat.me("Done", quote=(chat.contact, 12345))
    assert chat.write(answer((), [settled(1, "m2")])) == Written(0, 1, 0)
    [item] = chat.items()
    assert (item["status"], item["maybe_done"]) == ("open", True)
    # Only the fact that something was quoted is kept.
    assert chat.rows(
        "SELECT quote_author_key, quote_ts_ms, quote_lost FROM ingest.messages ORDER BY sent_ts_ms"
    ) == [
        {"quote_author_key": None, "quote_ts_ms": None, "quote_lost": lost}
        for lost in (False, True)
    ]


@pytest.mark.parametrize("action", [Action.DONE, Action.NOT_A_TASK])
@pytest.mark.parametrize("before", [False, True])
def test_closing_an_item_after_a_reply_does_not_show_what_the_reply_meant(
    database_url: str, action: Action, before: bool
) -> None:
    chat = Chat(database_url)
    chat.them("Could you send the survey")
    chat.them("Could you book the room")
    assert chat.write(answer([SURVEY, {**ROOM, "sources": ["m2"]}])) == Written(2, 0, 0)
    # The closed item counts even when its messages have left the window.
    chat.run("UPDATE ingest.messages SET sent_at = sent_at - interval '5 days'")
    if before:
        chat.close("Send the survey", action)
        chat.catch_up()
    chat.me("Done")
    if not before:
        chat.close("Send the survey", action)
    prepared = chat.prepare()
    [alias] = prepared.window.new_sources
    assert chat.commit(prepared, answer((), [settled(1, alias)])) == Written(0, 1, 0)
    room = chat.items()[1]
    assert (room["status"], room["maybe_done"]) == (("done", False) if before else ("open", True))


def test_a_request_the_owner_finished_does_not_return_with_one_more_citation(
    database_url: str,
) -> None:
    chat = Chat(database_url)
    chat.them("Could you send the survey")
    assert chat.write(answer([SURVEY])) == Written(1, 0, 0)
    chat.close("Send the survey", Action.DONE)
    chat.them("Thanks")
    assert chat.write(answer([{**SURVEY, "sources": ["m1", "m2"]}])) == Written(0, 0, 0)
    assert chat.summaries() == [("Send the survey", "done")]


def test_a_request_the_pipeline_closed_can_be_repeated(database_url: str) -> None:
    chat = Chat(database_url)
    chat.them("Could you send the survey")
    assert chat.write(answer([SURVEY])) == Written(1, 0, 0)
    chat.me("Done")
    assert chat.write(answer((), [settled(1, "m2")])) == Written(0, 1, 0)
    chat.them("It has not arrived")
    assert chat.write(answer([{**SURVEY, "sources": ["m1", "m3"]}])) == Written(1, 0, 0)
    assert chat.summaries() == [("Send the survey", "done"), ("Send the survey", "open")]


def test_other_words_from_an_uncited_message_are_shown(database_url: str) -> None:
    """An accepted duplicate: that message may hold a request the first pass missed."""
    chat = Chat(database_url)
    sent = [chat.them("Could you send the survey"), chat.them("The blue one, by Friday")]
    assert chat.write(answer([SURVEY])) == Written(1, 0, 0)
    chat.close("Send the survey", Action.NOT_A_TASK)
    chat.requeue(*sent)
    blue = entry("ask", "p1", "Send the blue survey", "m2")
    assert chat.write(answer([blue])) == Written(1, 0, 0)
    assert chat.summaries() == [("Send the survey", "dismissed"), ("Send the blue survey", "open")]


@pytest.mark.parametrize("edited", [False, True])
def test_a_dismissed_request_repeated_with_one_more_message_stays_dismissed(
    database_url: str, edited: bool
) -> None:
    chat = Chat(database_url)
    chat.them("Could you send the survey")
    thanks = chat.them("thankz") if edited else 0
    assert chat.write(answer([SURVEY])) == Written(1, 0, 0)
    ItemStore(database_url).apply_owner_action(
        chat.scope, chat.items()[0]["ref"], Action.NOT_A_TASK
    )
    if edited:
        chat.edit(thanks, "thanks")
    else:
        chat.them("thanks")
    assert chat.write(answer([{**SURVEY, "sources": ["m1", "m2"]}])) == Written(0, 0, 0)
    assert chat.summaries() == [("Send the survey", "dismissed")]


def test_an_owner_action_waits_for_the_commit(
    database_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    chat = Chat(database_url)
    chat.them("Could you send the survey")
    assert chat.write(answer([SURVEY])) == Written(1, 0, 0)
    ref = chat.items()[0]["ref"]
    chat.me("I sent the survey")
    prepared = chat.prepare()
    store = ItemStore(database_url)
    acting: list[Any] = []
    with ThreadPoolExecutor(max_workers=1) as pool:

        def race(*args: Any) -> Any:
            # The items are loaded, but nothing has been written to them yet.
            acting.append(pool.submit(store.apply_owner_action, chat.scope, ref, Action.NOT_A_TASK))
            with pytest.raises(TimeoutError):
                acting[0].result(timeout=0.5)
            return lineage(*args)

        lineage = materialize._lineage
        monkeypatch.setattr(materialize, "_lineage", race)
        assert chat.commit(prepared, answer((), [settled(1, "m2")])) == Written(0, 1, 0)
        # The owner acted on an open item, so the late click is refused and not half applied.
        with pytest.raises(InvalidTransition):
            acting[0].result(timeout=5)
    assert chat.items()[0]["status"] == "done"
    assert chat.events(ref)[-1] == ("pipeline", "auto_done")


@pytest.mark.parametrize("rejected", [False, True])
def test_rewording_knowledge_on_a_rerun_adds_nothing(database_url: str, rejected: bool) -> None:
    chat = Chat(database_url)
    first = chat.them("We will use the synthetic fixture and the blue label")
    second = chat.them("Agreed for the whole project")
    both = [decision("Use the fixture", "m1"), decision("Use the blue label", "m1")]
    assert chat.write(answer((), (), both[:1] if rejected else both)).candidates == (
        1 if rejected else 2
    )
    if rejected:
        chat.reject()
    before = chat.derived()
    for reworded in (
        decision("The fixture was chosen", "m1"),
        decision("The fixture was chosen", "m1", "m2", kind="reference"),
        both[0],
        decision("Use the fixture", "m2"),
    ):
        chat.requeue(first, second)
        assert chat.write(answer((), (), [reworded])) == Written(0, 0, 0)
        assert chat.derived() == before and chat.pending() == set()

    # An edit and a new message are new evidence.
    chat.edit(first, "We will use the other fixture")
    assert chat.write(answer((), (), [decision("Use the other one", "m1")])).candidates == 1
    chat.them("We also picked the green label")
    assert chat.write(answer((), (), [decision("Use the green label", "m3")])).candidates == 1


def test_a_deferred_message_does_not_revive_rejected_knowledge(database_url: str) -> None:
    chat = Chat(database_url)
    chat.them("We will use the synthetic fixture")
    chat.defer()
    chat.them("Agreed for the whole project")
    assert chat.write(answer((), (), [decision("Use the fixture", "m1", "m2")])).candidates == 1
    chat.reject()
    chat.retry()
    assert chat.write(answer((), (), [decision("The fixture was chosen", "m1")])).candidates == 0
    assert chat.candidates() == [("Use the fixture", "rejected")]


@pytest.mark.parametrize("rejected", [False, True])
def test_a_quote_erasure_rebuilds_knowledge_unless_it_was_rejected(
    database_url: str, rejected: bool
) -> None:
    chat = Chat(database_url)
    origin = chat.them("About the pretend event")
    chat.say(chat.contact, "We will use the fixture", quote=(chat.contact, origin))
    assert chat.write(answer((), (), [decision("Use the fixture", "m2")])).candidates == 1
    if rejected:
        chat.reject()
    chat.erase(origin)
    chat.collect()
    chat.write(answer((), (), [decision("Use the fixture", "m1")]))
    assert chat.candidates() == (
        [("", "rejected")] if rejected else [("", "retracted"), ("Use the fixture", "pending")]
    )


def test_a_vanishing_confidence_does_not_block_the_batch(database_url: str) -> None:
    chat = Chat(database_url)
    chat.them("We will use the synthetic fixture")
    faint = decision("Use the fixture", "m1", confidence=1e-60)
    assert chat.write(answer((), (), [faint])) == Written(0, 0, 1)
    assert chat.rows("SELECT confidence FROM knowledge.candidates") == [{"confidence": 0.0}]


def test_an_old_reply_with_a_new_message_cannot_close_a_reopened_item(database_url: str) -> None:
    chat = Chat(database_url)
    chat.them("Could you send the survey")
    assert chat.write(answer([SURVEY])) == Written(1, 0, 0)
    chat.me("Done")
    assert chat.write(answer((), [settled(1, "m2")])) == Written(0, 1, 0)
    chat.close("Send the survey", Action.REOPEN)
    chat.catch_up()
    chat.me("Good morning")
    assert chat.write(answer((), [settled(1, "m2", "m3")])) == Written(0, 1, 0)
    [item] = chat.items()
    assert (item["status"], item["maybe_done"]) == ("open", True)
    # New evidence alone still closes it.
    chat.me("Sent again")
    assert chat.write(answer((), [settled(1, "m4")])) == Written(0, 1, 0)
    assert chat.items()[0]["status"] == "done"


def test_an_old_reply_with_a_new_message_cannot_close_a_rewritten_request(
    database_url: str,
) -> None:
    chat = Chat(database_url)
    sent = chat.them("Could you send the survey")
    assert chat.write(answer([SURVEY])) == Written(1, 0, 0)
    chat.me("Done")
    chat.edit(sent, "Could you send the budget")
    chat.me("Good morning")
    budget = entry("ask", "p1", "Send the budget", "m1", same_as=1)
    assert chat.write(answer([budget], [settled(1, "m2", "m3")])) == Written(1, 1, 0)
    [item] = chat.items()
    assert (item["summary"], item["status"]) == ("Send the budget", "open")
    assert item["maybe_done"]


@pytest.mark.parametrize("collected", [True, False])
def test_a_reply_does_not_close_an_item_while_an_earlier_request_waits(
    database_url: str, collected: bool
) -> None:
    chat = Chat(database_url)
    survey = chat.them("Could you send the survey")
    assert chat.write(answer([SURVEY])) == Written(1, 0, 0)
    if collected:
        chat.them("Could you book the room")
        chat.defer()
    chat.me("Done")
    prepared = chat.prepare()
    if not collected:
        # The room was asked for before the reply, but reaches Relance after it.
        chat.clock -= 1000
        late = chat.clock - 500
        body: dict[str, object] = {"timestamp": late, "message": "Could you book the room"}
        assert chat.ingest.ingest({"sourceUuid": chat.contact, "dataMessage": body}) is not None
        chat.clock += 1000
    [alias] = prepared.window.new_sources
    assert chat.commit(prepared, answer((), [settled(1, alias)])) == Written(0, 1, 0)
    [item] = chat.items()
    assert (item["status"], item["maybe_done"]) == ("open", True)
    # A quote says which request was meant, whatever else waits.
    chat.me("Here it is", quote=(chat.contact, survey))
    prepared = chat.prepare()
    quoting = next(
        alias
        for alias, source in prepared.window.sources.items()
        if source.quote_timestamp == survey
    )
    assert chat.commit(prepared, answer((), [settled(1, quoting)])) == Written(0, 1, 0)
    assert chat.items()[0]["status"] == "done"


@pytest.mark.parametrize("stored", [True, False])
def test_a_quote_does_not_speak_for_an_unquoted_reply(database_url: str, stored: bool) -> None:
    chat = Chat(database_url)
    survey = chat.them("Could you send the survey")
    assert chat.write(answer([SURVEY])) == Written(1, 0, 0)
    chat.them("Could you book the room")
    if stored:
        assert chat.write(answer([{**ROOM, "sources": ["m2"]}])) == Written(1, 0, 0)
    else:
        chat.defer()
    chat.me("Which survey?", quote=(chat.contact, survey))
    chat.me("Done")
    prepared = chat.prepare()
    both = sorted(prepared.window.new_sources)
    assert chat.commit(prepared, answer((), [settled(1, *both)])) == Written(0, 1, 0)
    item = chat.items()[0]
    assert (item["status"], item["maybe_done"]) == ("open", True)
    # Replies that all quote the request still close it.
    chat.me("Here it is", quote=(chat.contact, survey))
    chat.me("And the second page", quote=(chat.contact, survey))
    prepared = chat.prepare()
    both = sorted(prepared.window.new_sources)
    assert chat.commit(prepared, answer((), [settled(1, *both)])) == Written(0, 1, 0)
    assert chat.items()[0]["status"] == "done"


def test_an_unquoted_reply_from_before_a_waiting_request_still_counts(database_url: str) -> None:
    chat = Chat(database_url)
    survey = chat.them("Could you send the survey")
    assert chat.write(answer([SURVEY])) == Written(1, 0, 0)
    chat.me("Done")
    prepared = chat.prepare()
    chat.leases.release(prepared.lease)
    waiting = chat.message(chat.them("Could you book the room"))
    chat.me("Here it is", quote=(chat.contact, survey))
    chat.collect()
    chat.run(
        "UPDATE core.extraction_pending SET ready_at = now() + interval '1 hour' "
        "WHERE message_id = %s",
        waiting,
    )
    prepared = chat.prepare()
    both = sorted(prepared.window.new_sources)
    assert len(both) == 2
    assert chat.commit(prepared, answer((), [settled(1, *both)])) == Written(0, 1, 0)
    assert chat.items()[0]["status"] == "done"


def test_a_message_sent_after_the_reply_does_not_make_it_doubtful(database_url: str) -> None:
    chat = Chat(database_url)
    chat.them("Could you send the survey")
    assert chat.write(answer([SURVEY])) == Written(1, 0, 0)
    chat.me("Done")
    prepared = chat.prepare()
    chat.them("Could you book the room")
    assert chat.commit(prepared, answer((), [settled(1, "m2")])) == Written(0, 1, 0)
    assert chat.items()[0]["status"] == "done"


@pytest.mark.parametrize("confidence", [0.9, 0.6])
def test_rerunning_a_request_and_the_reply_that_settled_it_adds_nothing(
    database_url: str, confidence: float
) -> None:
    chat = Chat(database_url)
    ask = chat.them("Could you send the survey")
    assert chat.write(answer([SURVEY])) == Written(1, 0, 0)
    reply = chat.me("Done")
    assert chat.write(answer((), [settled(1, "m2", confidence=confidence)])) == Written(0, 1, 0)
    before = chat.derived()
    for summary in ("Send the survey", "Send over the survey"):
        chat.requeue(ask, reply)
        again = {**SURVEY, "summary": summary, "sources": ["m1", "m2"]}
        assert chat.write(answer([again])) == Written(0, 0, 0)
    assert chat.derived() == before
