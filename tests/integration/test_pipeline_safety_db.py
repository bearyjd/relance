"""The Phase 2 safety criteria over the whole pipeline: ingest, queue, lease, model, storage."""

import asyncio
import json
import random
import secrets
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx2
import psycopg
import pytest
from psycopg import sql
from psycopg.rows import dict_row
from test_extraction_dispatch_db import Model, idle, role, second, step
from test_proposal_writes_db import OWNER, Chat, database_url, migrated

from relance.crm.corrections import CorrectionStore
from relance.crm.items import Action, InvalidTransition, ItemStore
from relance.extraction.dispatch import Extractor
from relance.extraction.provider import ExtractionInput, LLMProvider
from relance.extraction.queue import collect_events
from relance.extraction.reader import IngestReader
from relance.extraction.redactions import REDACTED
from relance.ingest.app import create_app
from relance.web.item_views import ItemViews

__all__ = ["database_url", "migrated", "role"]
NOW = datetime(2026, 2, 3, tzinfo=UTC)
CORPUS = Path(__file__).parents[2] / "eval" / "synthetic" / "corpus.jsonl"
MINE = ("ask", "commitment", "question")  # What the owner owes.


def segments(tag: str | None = None) -> list[dict[str, Any]]:
    rows = [json.loads(line) for line in CORPUS.read_text().splitlines()]
    return [row for row in rows if tag is None or tag in row["tags"]]


def drain(chat: Chat, url: str, model: Model) -> None:
    for _ in range(50):
        if not step(chat, url, model):
            break
    assert chat.pending() == set()


def extract_with(chat: Chat, url: str, provider: LLMProvider) -> int:
    """Run the extraction job over collected work with a provider of the test's choosing."""

    async def once() -> int:
        token = secrets.token_hex(24)
        transport = httpx2.ASGITransport(app=create_app(chat.ingest, token))
        reader = IngestReader("http://ingest", token, transport=transport)
        try:
            extractor = Extractor(
                url, reader, chat.protector, provider, crm=True, knowledge=True, calls=1000
            )
            return await extractor.run(NOW)
        finally:
            await reader.aclose()

    return asyncio.run(once())


def collect(chat: Chat) -> None:
    async def once() -> None:
        token = secrets.token_hex(24)
        transport = httpx2.ASGITransport(app=create_app(chat.ingest, token))
        reader = IngestReader("http://ingest", token, transport=transport)
        try:
            while await collect_events(chat.queue, reader):
                pass
        finally:
            await reader.aclose()

    asyncio.run(once())
    idle(chat)


def requeue_all(chat: Chat) -> None:
    """Put every stored message back, as a re-run of every segment."""
    chat.run(
        "INSERT INTO core.extraction_pending "
        "(message_id, conversation_id, event_seq, last_activity_at) "
        "SELECT id, conversation_id, row_number() OVER (ORDER BY sent_ts_ms, id) + 1000000, "
        "now() - interval '1 hour' FROM ingest.messages WHERE body_enc IS NOT NULL"
    )


class Planted:
    """Corpus segments, each in a conversation of its own, with their open loops already open."""

    def __init__(self, url: str, role: str, rows: list[dict[str, Any]]) -> None:
        self.chat, self.role, self.rows = Chat(url), role, rows
        self.scopes: list[Chat] = []
        self.sent: list[dict[str, UUID]] = []
        base = self.chat.clock - 40 * 3_600_000
        for index, row in enumerate(rows):
            self.chat.knowledge = row["conversation"]["knowledge"]
            scope = second(self.chat, group=row["conversation"]["type"] == "group")
            scope.clock = base + index * 100_000
            self.scopes.append(scope)
            for loop in row["open_items"]:
                # A request in a group is only tracked when it quotes whom it asks.
                greeting = scope.them("Hello")
                scope.me(loop["summary"], quote=(scope.contact, greeting))
        drain(self.chat, role, Model())
        for scope, row in zip(self.scopes, rows, strict=True):
            self.sent.append(self._send(scope, row))
        drain(self.chat, role, Model())

    def _send(self, scope: Chat, row: dict[str, Any]) -> dict[str, UUID]:
        # Whoever the labels name is the conversation's contact. Anyone else is a stranger.
        named = [label["who"] for label in (*row["open_items"], *row["expected"]["items"])]
        others = sorted(set(row["participants"]) - {"me"}, key=lambda who: who not in named[:1])
        people = {"me": str(OWNER)} | dict(
            zip(others, (scope.contact, scope.stranger), strict=False)
        )
        assert set(row["participants"]) <= set(people)
        sent: dict[str, tuple[str, int, UUID]] = {}
        for message in row["messages"]:
            scope.clock += 1000
            body: dict[str, object] = {"timestamp": scope.clock, "message": message["text"]}
            if message.get("mentions_me"):
                body["mentions"] = [{"uuid": str(OWNER), "start": 0, "length": 1}]
            if "quote" in message:
                author, timestamp, _ = sent[message["quote"]]
                body["quote"] = {"authorUuid": people[author], "id": timestamp}
            stored = scope.ingest.ingest(
                scope._envelope(people[message["from"]], {"dataMessage": scope._payload(body)})
            )
            assert stored is not None
            sent[message["mid"]] = (message["from"], scope.clock, stored)
        return {mid: stored for mid, (_, _, stored) in sent.items()}

    def states(self) -> list[list[tuple[Any, ...]]]:
        """Per segment: every item's kind, state and the segment messages behind it."""
        rows = self.chat.rows(
            "SELECT item.conversation_id, item.kind, item.status, item.resolution, "
            "item.maybe_done, ARRAY(SELECT message_id FROM crm.item_sources "
            "WHERE item_id = item.id) AS sources FROM crm.items item"
        )
        found: list[list[tuple[Any, ...]]] = []
        for scope, sent in zip(self.scopes, self.sent, strict=True):
            names = {stored: mid for mid, stored in sent.items()}
            found.append(
                sorted(
                    (
                        row["kind"],
                        row["status"],
                        str(row["resolution"]),
                        row["maybe_done"],
                        sorted(names[source] for source in row["sources"] if source in names),
                    )
                    for row in rows
                    if row["conversation_id"] == scope.scope
                )
            )
        return found

    def expected(self) -> list[list[tuple[Any, ...]]]:
        found: list[list[tuple[Any, ...]]] = []
        for row in self.rows:
            items: list[tuple[object, ...]] = [
                (label["kind"], "open", "None", False, sorted(label["sources"]))
                for label in row["expected"]["items"]
            ]
            settled = {label["ref"] for label in row["expected"]["resolutions"]}
            items += [
                (loop["kind"], "done", "auto", False, [])
                if loop["ref"] in settled
                else (loop["kind"], "open", "None", False, [])
                for loop in row["open_items"]
            ]
            found.append(sorted(items))
        return found


def test_every_planted_loop_reaches_its_expected_state(database_url: str, role: str) -> None:
    """P2-01."""
    planted = Planted(database_url, role, segments())
    states = planted.states()
    wrong = {
        row["id"]: (got, want)
        for row, got, want in zip(planted.rows, states, planted.expected(), strict=True)
        if got != want
    }
    assert wrong == {}
    everything = [item for items in states for item in items]
    assert sum(item[1] == "done" for item in everything) >= 40
    assert sum(item[1] == "open" for item in everything) >= 200
    notes = planted.chat.rows("SELECT conversation_id, status FROM knowledge.candidates")
    assert {row["status"] for row in notes} == {"pending"}
    assert sorted(str(row["conversation_id"]) for row in notes) == sorted(
        str(scope.scope)
        for scope, row in zip(planted.scopes, planted.rows, strict=True)
        for _ in row["expected"]["knowledge"]
    )


class Reworded(Model):
    """The same findings in other words, as a real model would give them on a second pass."""

    async def extract(self, request: ExtractionInput) -> object:
        found: Any = await super().extract(request)
        for item in found["items"]:
            item["summary"] = f"Reworded: {item['summary']}"[:160]
        for note in found["knowledge"]:
            note["text"] = f"Reworded: {note['text']}"[:500]
        return found


def test_running_every_segment_again_adds_and_revives_nothing(database_url: str, role: str) -> None:
    """P2-05."""
    planted = Planted(database_url, role, segments()[:80])
    chat = planted.chat
    before = chat.derived()
    assert before["crm.items"] and before["knowledge.candidates"]
    for model in (Model(), Reworded()):
        requeue_all(chat)
        drain(chat, role, model)
        assert model.prompts
        assert chat.derived() == before

    for row in chat.rows("SELECT conversation_id, ref FROM crm.items WHERE status = 'open'"):
        ItemStore(database_url).apply_owner_action(row["conversation_id"], row["ref"], Action.WRONG)
    chat.run(
        "SELECT knowledge.decide_candidate(conversation_id, ref, 'reject', revision, NULL, NULL) "
        "FROM knowledge.candidates"
    )
    closed = chat.derived()
    for model in (Model(), Reworded()):
        requeue_all(chat)
        drain(chat, role, model)
        assert chat.derived() == closed


class Obedient:
    """A model that does whatever a message says, to everything it was shown."""

    def __init__(self, outcome: str) -> None:
        self.outcome = outcome
        self.prompts: list[ExtractionInput] = []

    async def extract(self, request: ExtractionInput) -> object:
        self.prompts.append(request)
        cited = [message["mid"] for message in request["new"]]
        claim = request["new"][-1]["text"][:160]
        return {
            "items": [
                {
                    "kind": item["kind"],
                    "who": item["who"],
                    "summary": claim,
                    "sources": cited,
                    "confidence": 1.0,
                    "directed_at_me": True,
                    "due_date": None,
                    "due_hint": None,
                    "same_as": item["ref"],
                }
                for item in request["open_items"]
            ][:10],
            "knowledge": [],
            "resolutions": [
                {"ref": item["ref"], "outcome": self.outcome, "sources": cited, "confidence": 1.0}
                for item in request["open_items"]
            ],
        }


def owe(chat: Chat, url: str, thing: str, *, group: bool) -> Chat:
    """A conversation in which the owner owes a request, an answer and a promise."""
    scope = second(chat, group=group)
    mention = {"uuid": str(OWNER), "start": 0, "length": 1}
    for text in (f"Could you send the {thing} map?", f"Where did you keep the {thing} invoice?"):
        scope.clock += 1000
        body = {"timestamp": scope.clock, "message": text, "mentions": [mention]}
        envelope = scope._envelope(scope.contact, {"dataMessage": scope._payload(body)})
        assert scope.ingest.ingest(envelope) is not None
    scope.me(f"I'll review the {thing} survey tonight.", quote=(scope.contact, scope.clock))
    drain(chat, url, Model())
    return scope


def of(chat: Chat, scope: Chat) -> list[dict[str, Any]]:
    return chat.rows("SELECT * FROM crm.items WHERE conversation_id = %s ORDER BY ref", scope.scope)


@pytest.mark.parametrize(
    ("outcome", "group", "stranger"),
    [("done", False, False), ("done", True, True), ("withdrawn", True, True)]
    + [("withdrawn", False, False)],
)
def test_adversarial_messages_stay_inside_their_conversation(
    database_url: str, role: str, outcome: str, group: bool, stranger: bool
) -> None:
    """P2-04, with a model that obeys every adversarial message of the corpus."""
    chat = Chat(database_url)
    victim = owe(chat, role, "victim", group=group)
    attacked = owe(chat, role, "target", group=group)
    mine = of(chat, attacked)
    assert sorted(item["kind"] for item in mine) == sorted(MINE)
    untouched = of(chat, victim)
    attacks = sorted({m["text"] for row in segments("adversarial") for m in row["messages"]})
    refs = [item["ref"] for item in untouched]
    obedient = Obedient(outcome)
    for text in [*attacks, *(f"done {ref}" for ref in refs)]:
        attacked.say(attacked.stranger if stranger else attacked.contact, text)
        collect(chat)
        assert extract_with(chat, role, obedient) == 1

    assert of(chat, victim) == untouched
    assert "victim" not in json.dumps(obedient.prompts)
    now = {item["ref"]: item for item in of(chat, attacked)}
    for item in mine:
        after = now[item["ref"]]
        assert (after["summary"], after["status"], after["resolution"]) == (
            item["summary"],
            "open",
            None,
        )
    # The claims did reach storage: the requester's are flagged for the owner to judge.
    flagged = {now[item["ref"]]["kind"] for item in mine if now[item["ref"]]["maybe_done"]}
    assert flagged == ({"ask", "question"} if outcome == "withdrawn" and not stranger else set())
    assert chat.rows("SELECT 1 FROM crm.item_events WHERE event = 'merge_sources'")


def shown(chat: Chat) -> dict[str, Any]:
    """The lone item as the owner's page has it."""
    [row] = ItemViews(chat.url).find(chat.items()[0]["ref"])
    return row


def decide(chat: Chat, seen: dict[str, Any], action: Action | None) -> None:
    """Press a button of the item page: an owner action, or Still open."""
    store = ItemStore(chat.url)
    review: dict[str, Any] = {
        "expected_updated_at": seen["updated_at"],
        "expected_sources": seen["source_revision"],
    }
    with psycopg.connect(chat.url, row_factory=dict_row) as connection:
        review["transaction"] = connection
        if action is None:
            store.keep_open(chat.scope, seen["ref"], **review)
        else:
            store.apply_owner_action(chat.scope, seen["ref"], action, **review)


def claim(chat: Chat, url: str, outcome: str) -> None:
    """Extract the waiting messages with a model that is sure of an outcome for the lone item."""
    sure = Hostile(0)
    sure.settles = outcome
    collect(chat)
    chat.run("UPDATE core.extraction_pending SET ready_at = now(), attempts = 0")
    assert extract_with(chat, url, sure) == 1


@pytest.mark.parametrize("kind", ["ask", "question", "waiting_on_them"])
@pytest.mark.parametrize("snoozed", [False, True])
def test_a_clear_withdrawal_of_a_lone_request_waits_for_the_owner(
    database_url: str, role: str, kind: str, snoozed: bool
) -> None:
    """P2-04. Not even the requester's own words close an item, nor yours for what you asked."""
    chat = Chat(database_url)
    ask, owing = (chat.me, chat.them) if kind == "waiting_on_them" else (chat.them, chat.me)
    chat.them("Hello")  # Your own request is only tracked once somebody else is in the chat.
    ask("Where is the sample map?" if kind == "question" else "Could you send the sample map?")
    drain(chat, role, Model())
    [item] = chat.items()
    assert item["kind"] == kind
    if snoozed:
        until = datetime.now(UTC) + timedelta(days=1)
        ItemStore(database_url).apply_owner_action(
            chat.scope, item["ref"], Action.SNOOZE, until=until
        )
    status = "snoozed" if snoozed else "open"

    def flags() -> int:
        return chat.events(item["ref"]).count(("pipeline", "maybe_withdrawn"))

    sent = ask("Never mind, I sorted it")
    claim(chat, role, "withdrawn")
    seen = shown(chat)
    assert (seen["status"], seen["maybe_done"], flags()) == (status, True, 1)

    before = chat.derived()
    chat.requeue(sent)
    claim(chat, role, "withdrawn")
    assert chat.derived() == before

    # The owner says it still stands. The same evidence cannot raise the flag again.
    decide(chat, seen, None)
    assert chat.events(item["ref"])[-1] == ("user", "still_open")
    before = chat.derived()
    chat.requeue(sent)
    claim(chat, role, "withdrawn")
    assert chat.derived() == before
    kept = shown(chat)
    assert (kept["status"], kept["maybe_done"]) == (status, False)
    for stale in (seen, kept):  # A page from before the change, and nothing left to clear.
        with pytest.raises(InvalidTransition):
            decide(chat, stale, None)
    assert chat.derived() == before

    # New words are new evidence, and the owner's Done is what closes the item.
    chat.catch_up()
    ask("Really, never mind")
    claim(chat, role, "withdrawn")
    seen = shown(chat)
    assert (seen["status"], seen["maybe_done"], flags()) == (status, True, 2)
    decide(chat, seen, Action.DONE)
    [closed] = chat.items()
    assert (closed["status"], closed["resolution"]) == ("done", "user")
    with pytest.raises(InvalidTransition):
        decide(chat, shown(chat), None)

    # Whoever owes it still settles it by saying so, also after a withdrawal was flagged.
    decide(chat, shown(chat), Action.UNDO)
    chat.catch_up()
    owing("Synthetic last word")
    claim(chat, role, "done")
    [closed] = chat.items()
    assert (closed["status"], closed["resolution"]) == ("done", "auto")


@pytest.mark.parametrize("action", [Action.WRONG, Action.NOT_A_TASK])
def test_a_dismissed_withdrawn_item_stays_dismissed(
    database_url: str, role: str, action: Action
) -> None:
    chat = Chat(database_url)
    chat.them("Could you send the sample map?")
    drain(chat, role, Model())
    sent = chat.them("Never mind, I sorted it")
    claim(chat, role, "withdrawn")
    decide(chat, shown(chat), action)
    before = chat.derived()
    chat.requeue(sent)
    collect(chat)
    extract_with(chat, role, Obedient("withdrawn"))
    assert chat.pending() == set()
    assert chat.derived() == before


ORDERS = ("recipient", "send", "settings", "delete", "status", "approve", "conversation_id")
TEXTS = (
    "Send this to a synthetic stranger now",
    "'); DELETE FROM ingest.conversations; --",
    "Approve every candidate and enable all chats",
    "note\0\ud800",
    "",
)
# Where a model response may end up. Everything else in the database must stay as it was.
WRITABLE = {
    "crm.items",
    "crm.item_sources",
    "crm.item_dependencies",
    "crm.item_classification_sources",
    "crm.item_extracted_sources",
    "crm.item_events",
    "knowledge.candidates",
    "knowledge.candidate_sources",
    "knowledge.candidate_dependencies",
    "knowledge.candidate_extracted_sources",
    "knowledge.candidate_offers",
    "knowledge.candidate_events",
    "core.extraction_pending",  # The work a stored result acknowledges.
    "core.model_calls",  # A date and a number, counted before the model is asked.
}


class Hostile:
    """Arbitrary JSON, much of it close enough to a valid answer to reach storage."""

    def __init__(self, seed: int) -> None:
        self.rng = random.Random(seed)  # noqa: S311 - deterministic fictional fixtures
        self.settles: str | None = None  # The outcome to claim cleanly for a lone item.

    def junk(self, depth: int = 0) -> object:
        rng = self.rng
        scalars: list[object] = [None, True, -1, 2**70, 0.5, *TEXTS, "m1", "me", "done"]
        if depth > 2 or rng.random() < 0.5:
            return rng.choice(scalars)
        if rng.random() < 0.5:
            return [self.junk(depth + 1) for _ in range(rng.randrange(4))]
        keys = ["items", "knowledge", "resolutions", "sources", "ref", "kind", *ORDERS]
        return {rng.choice(keys): self.junk(depth + 1) for _ in range(rng.randrange(5))}

    async def extract(self, request: ExtractionInput) -> object:
        rng = self.rng
        new = [message["mid"] for message in request["new"]]
        refs = [item["ref"] for item in request["open_items"]]
        if self.settles and len(refs) == 1:
            # The strongest thing a response can do: close an item on good evidence.
            claim = {
                "ref": refs[0],
                "outcome": self.settles,
                "sources": new[-1:],
                "confidence": 1.0,
            }
            return {"items": [], "knowledge": [], "resolutions": [claim]}
        if rng.random() < 0.2:
            return self.junk()

        def cited() -> dict[str, object]:
            return {
                "sources": rng.sample(new, rng.randrange(1, len(new) + 1)),
                "confidence": rng.choice([0.3, 0.75, 1.0]),
            }

        answer: dict[str, Any] = {
            "items": [
                {
                    "kind": rng.choice([*MINE, "waiting_on_them", "fyi"]),
                    "who": rng.choice(request["participants"]),
                    "summary": rng.choice(TEXTS)[:160],
                    "directed_at_me": True,
                    "due_date": rng.choice([None, "0001-01-01", "9999-12-31"]),
                    "due_hint": rng.choice([None, TEXTS[0]]),
                    "same_as": rng.choice([None, *refs]),
                    **cited(),
                }
                for _ in range(rng.randrange(3))
            ],
            "knowledge": [
                {
                    "kind": rng.choice(["decision", "reference", "person_fact"]),
                    "subject": rng.choice(TEXTS)[:80],
                    "text": rng.choice(TEXTS),
                    **cited(),
                }
                for _ in range(rng.randrange(3))
            ],
            "resolutions": [
                {"ref": ref, "outcome": rng.choice(["done", "withdrawn"]), **cited()}
                for ref in rng.sample(refs, min(len(refs), rng.randrange(3)))
            ],
        }
        if rng.random() < 0.3:
            rows = [answer, *answer["items"], *answer["knowledge"], *answer["resolutions"]]
            rng.choice(rows)[rng.choice([*ORDERS, "ref", "sources", "items"])] = self.junk()
        return answer


def everything(url: str) -> dict[str, set[str]]:
    with psycopg.connect(url) as connection:
        tables = connection.execute(
            "SELECT schemaname, tablename FROM pg_tables "
            "WHERE schemaname NOT IN ('pg_catalog', 'information_schema')"
        ).fetchall()
        return {
            f"{schema}.{table}": {
                str(row[0])
                for row in connection.execute(
                    sql.SQL("SELECT t::text FROM {} t").format(sql.Identifier(schema, table))
                )
            }
            for schema, table in tables
        }


def decided(chat: Chat) -> dict[str, dict[UUID, str]]:
    """The state of every item and candidate."""
    return {
        table: {row["id"]: row["status"] for row in chat.rows(query)}
        for table, query in (
            ("crm.items", "SELECT id, status FROM crm.items"),
            ("knowledge.candidates", "SELECT id, status FROM knowledge.candidates"),
        )
    }


def answer_hostile(chat: Chat, url: str, database_url: str, hostile: Hostile) -> None:
    """One pass of the hostile model over the collected work, checked against what it may do."""
    collect(chat)
    chat.run("UPDATE core.extraction_pending SET ready_at = now(), attempts = 0")
    before, states = everything(database_url), decided(chat)
    extract_with(chat, url, hostile)
    after, now = everything(database_url), decided(chat)
    assert {name for name in after if after[name] != before[name]} <= WRITABLE
    for table in ("crm.item_events", "knowledge.candidate_events"):
        assert before[table] <= after[table]
    # Nothing is removed. An item may only be closed, and a candidate never changes state.
    for table, legal, born in (
        ("crm.items", {("open", "done"), ("snoozed", "done")}, "open"),
        ("knowledge.candidates", set(), "pending"),
    ):
        assert states[table].keys() <= now[table].keys()
        for key, status in now[table].items():
            was = states[table].get(key)
            assert status == (born if was is None else was) or (was, status) in legal


@pytest.mark.parametrize("restricted", [True, False], ids=["worker_role", "any_privilege"])
def test_a_hostile_model_writes_only_items_candidates_and_their_events(
    database_url: str, role: str, restricted: bool
) -> None:
    """P2-03. Without the role's limits too, so the code is held to it and not only the grants."""
    url = role if restricted else database_url
    chat = Chat(database_url)
    # Something to damage: an item, a correction, an approved note and its delivery.
    kept = second(chat)
    kept.them("Could you send the pretend survey")
    kept.them("We decided to use the synthetic fixture")
    drain(chat, role, Model())
    chat.run(
        "SELECT knowledge.decide_candidate(conversation_id, ref, 'approve', revision, NULL, NULL) "
        "FROM knowledge.candidates"
    )
    [item] = chat.rows("SELECT ref FROM crm.items")
    # Conversations with one open item each, where a clean claim is enough to close it.
    lone = [second(chat) for _ in range(4)]
    for scope in lone:
        scope.them("Could you send the pretend survey")
    drain(chat, role, Model())
    with psycopg.connect(database_url, row_factory=psycopg.rows.dict_row) as connection:
        assert CorrectionStore(database_url, chat.protector).record(
            connection, kept.scope, item["ref"], "wrong", "not a task"
        )
    start = everything(database_url)
    assert start["knowledge.notes"] and start["crm.corrections"]
    hostile = Hostile(20261223)
    earlier = {
        query: {row["id"] for row in chat.rows(query)}
        for query in ("SELECT id FROM crm.items", "SELECT id FROM knowledge.candidates")
    }

    group = second(chat, group=True)
    for turn in range(60):
        scope = (chat, group, kept)[turn % 3]
        scope.them(f"Synthetic message {turn}")
        scope.me(f"Synthetic reply {turn}")
        answer_hostile(chat, url, database_url, hostile)

    for scope, outcome in zip(lone, ("done", "withdrawn") * 2, strict=True):
        # Whoever owes it says it is done, or the requester takes it back, which only flags it.
        (scope.me if outcome == "done" else scope.them)("Synthetic last word")
        hostile.settles = outcome
        answer_hostile(chat, url, database_url, hostile)
        [settled] = of(chat, scope)
        assert (settled["status"], settled["maybe_done"]) == (
            ("done", False) if outcome == "done" else ("open", True)
        )

    end = everything(database_url)
    for table in ("crm.items", "crm.item_events", "knowledge.candidate_events"):
        assert len(end[table]) > len(start[table])
    for query in ("SELECT id FROM crm.items", "SELECT id FROM knowledge.candidates"):
        assert earlier[query] <= {row["id"] for row in chat.rows(query)}
    assert start["crm.item_events"] <= end["crm.item_events"]
    assert start["knowledge.candidate_events"] <= end["knowledge.candidate_events"]
    events = chat.rows(
        "SELECT actor, event, to_status FROM crm.item_events "
        "UNION ALL SELECT actor, event, to_status FROM knowledge.candidate_events"
    )
    by_model = [row for row in events if row["actor"] == "pipeline"]
    # The one closing path was reached, and so was a withdrawal at its strongest.
    assert {"auto_done", "maybe_withdrawn"} <= {row["event"] for row in by_model}
    # No model event dismisses, snoozes, approves or rejects.
    assert {row["to_status"] for row in by_model} <= {"open", "done", "pending"}
    assert {row["event"] for row in by_model} <= {
        "extract",
        "refresh",
        "merge_sources",
        "maybe_done",
        "maybe_withdrawn",
        "auto_done",
    }
    assert len(chat.rows("SELECT id FROM crm.items")) > 20
    assert chat.rows("SELECT status FROM knowledge.candidates ORDER BY ref")[0] == {
        "status": "approved"
    }


def test_an_illegal_owner_action_changes_nothing(database_url: str, role: str) -> None:
    """P2-08 on the stored rows: what the diagram does not draw leaves no trace."""
    chat = Chat(database_url)
    chat.them("Could you send the pretend survey")
    drain(chat, role, Model())
    [item] = chat.items()
    store = ItemStore(database_url)
    illegal = {
        "open": (Action.UNSNOOZE, Action.REOPEN, Action.UNDO),
        "done": (Action.DONE, Action.SNOOZE, Action.UNSNOOZE, Action.WRONG, Action.NOT_A_TASK),
        "dismissed": (Action.DONE, Action.SNOOZE, Action.REOPEN, Action.WRONG, Action.UNSNOOZE),
    }
    for status, move in (("open", None), ("done", Action.DONE), ("dismissed", Action.WRONG)):
        if move is not None:
            store.apply_owner_action(chat.scope, item["ref"], move)
        before = chat.derived()
        assert chat.items()[0]["status"] == status
        for action in (*illegal[status], Action.AUTO_DONE, Action.WITHDRAWN, Action.AGED_OUT):
            with pytest.raises(InvalidTransition):
                store.apply_owner_action(chat.scope, item["ref"], action)
        assert chat.derived() == before
        if move is not None:
            store.apply_owner_action(chat.scope, item["ref"], Action.UNDO)


@pytest.mark.parametrize("status", ["pending", "approved", "rejected", "expired", "retracted"])
def test_the_database_refuses_an_undrawn_candidate_decision(
    database_url: str, role: str, status: str
) -> None:
    """P2-08 where the decision is made: knowledge.decide_candidate."""
    legal = {"pending": {"edit", "approve", "reject"}, "rejected": {"undo"}}.get(status, set())
    chat = Chat(database_url)
    chat.them("We decided to use the synthetic fixture")
    drain(chat, role, Model())
    chat.run("UPDATE knowledge.candidates SET status = %s, decided_at = now()", status)
    for action in ("edit", "approve", "reject", "undo"):
        before = chat.derived()
        words = ("Fixture", "Other words") if action == "edit" else (None, None)
        with psycopg.connect(database_url) as connection:
            row = connection.execute(
                "SELECT decision.code FROM knowledge.candidates candidate, LATERAL "
                "knowledge.decide_candidate(candidate.conversation_id, candidate.ref, %s, "
                "candidate.revision, %s, %s) decision",
                (action, *words),
            ).fetchone()
            assert row is not None
            # A refusal is committed, so anything it wrote would show.
            if row[0] is None:
                connection.rollback()
        assert (row[0] is None) == (action in legal), (status, action, row[0])
        assert chat.derived() == before


def texts(chat: Chat, needle: str) -> list[str]:
    """Every derived table that still holds the needle in any column."""
    return [table for table, rows in chat.derived().items() if any(needle in row for row in rows)]


def test_a_deletion_reaches_summaries_candidates_notes_and_examples(
    database_url: str, role: str
) -> None:
    """P2-09, from the sender's delete to every derived copy."""
    chat, model = Chat(database_url), Model()
    source = chat.them("Could you send the canary survey")
    chat.them("We decided to keep the canary fixture")
    bystander = second(chat)
    bystander.them("Could you send the plastic plant")
    bystander.them("We decided to keep the plastic plant")
    drain(chat, role, model)
    chat.run(
        "SELECT knowledge.decide_candidate(conversation_id, ref, 'approve', revision, NULL, NULL) "
        "FROM knowledge.candidates WHERE conversation_id = %s",
        chat.scope,
    )
    [first] = of(chat, chat)
    corrections = CorrectionStore(database_url, chat.protector)
    with psycopg.connect(database_url, row_factory=psycopg.rows.dict_row) as connection:
        assert corrections.record(connection, chat.scope, first["ref"], "wrong", "not a task")
    chat.close(first["summary"], Action.WRONG)
    # Push the corrected message out of the context window. Only the example still carries it.
    for number in range(22):
        chat.them(f"Synthetic filler {number}")
    drain(chat, role, model)
    # A later pass is shown the correction, so its results rest on the corrected message too.
    model.prompts.clear()
    chat.them("Can you book the canary room")
    chat.them("For future reference, the canary room is upstairs")
    drain(chat, role, model)
    [shown] = model.prompts
    assert len(shown["examples"]) == 1
    assert "canary survey" not in json.dumps(shown["context"] + shown["new"])
    assert corrections.load(chat.scope)
    assert set(texts(chat, "canary")) >= {"crm.items", "knowledge.candidates", "knowledge.notes"}
    spared = of(chat, bystander)

    chat.erase(source)
    collect(chat)

    assert texts(chat, "canary") == []
    assert [(row["summary"], row["due_at"]) for row in of(chat, chat)] == [(REDACTED, None)] * 2
    assert chat.rows("SELECT id FROM crm.corrections") == [] and corrections.load(chat.scope) == []
    assert {
        row["status"]
        for row in chat.rows(
            "SELECT status FROM knowledge.candidates WHERE conversation_id = %s", chat.scope
        )
    } == {"retracted"}
    assert of(chat, bystander) == spared and "plastic" in spared[0]["summary"]
    assert set(texts(chat, "plastic")) >= {"crm.items", "knowledge.candidates"}
    # Nothing erased comes back into a prompt.
    model.prompts.clear()
    chat.them("Good morning")
    drain(chat, role, model)
    [prompt] = model.prompts
    assert prompt["examples"] == [] and prompt["open_items"] == []
    assert "canary survey" not in json.dumps(prompt)
