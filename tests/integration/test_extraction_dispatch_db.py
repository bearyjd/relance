"""Run the simulated extraction end to end as the worker's restricted database role."""

import asyncio
import json
import secrets
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx2
import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg import sql
from psycopg.rows import dict_row
from sqlalchemy.engine import make_url
from test_proposal_writes_db import OWNER, Chat, database_url, migrated

from relance import worker as worker_module
from relance.crm.corrections import CorrectionStore
from relance.crm.items import Action
from relance.db.limits import LIMITS
from relance.deploy import worker_grants
from relance.extraction.dispatch import Extractor
from relance.extraction.examples import Feedback
from relance.extraction.fake import FakeLLM
from relance.extraction.provider import ExtractionInput
from relance.extraction.queue import collect_events
from relance.extraction.reader import IngestReader
from relance.ingest.app import create_app
from relance.ingest.retention import expire_bodies

__all__ = ["database_url", "migrated"]
NOW = datetime(2026, 2, 3, tzinfo=UTC)
CORPUS = Path(__file__).parents[2] / "eval" / "synthetic" / "corpus.jsonl"


class Model(FakeLLM):
    """The simulated model, which records each prompt and can do something else first."""

    def __init__(self) -> None:
        self.prompts: list[ExtractionInput] = []
        self.before: Callable[[], None] = lambda: None

    async def extract(self, request: ExtractionInput) -> object:
        self.prompts.append(request)
        self.before()
        return await super().extract(request)


def fail() -> None:
    raise RuntimeError("Synthetic provider limit")


def grant(url: str, role: str, *, extraction: bool) -> None:
    with psycopg.connect(url) as connection:
        for statement in worker_grants(extraction=extraction):
            if "relance_worker" in statement:
                connection.execute(statement.replace("relance_worker", role).encode())


@pytest.fixture
def role(database_url: str) -> Iterator[str]:
    """The URL of a worker role that may extract."""
    name, password = f"extract_{uuid4().hex}", secrets.token_hex(16)
    with psycopg.connect(database_url, autocommit=True) as admin:
        admin.execute("CREATE VIEW core.compose_deployment AS SELECT '{}'::jsonb AS value")
        admin.execute(
            sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                sql.Identifier(name), sql.Literal(password)
            )
        )
        try:
            grant(database_url, name, extraction=True)
            url = make_url(database_url).set(username=name, password=password)
            yield url.render_as_string(hide_password=False)
        finally:
            admin.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(name)))
            admin.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(name)))


def step(
    chat: Chat,
    url: str,
    model: Model,
    *,
    crm: bool = True,
    knowledge: bool = True,
    calls: int = 1000,
) -> int:
    """Collect everything, let the idle time pass, and run the extraction job once."""

    async def once() -> int:
        token = secrets.token_hex(24)
        transport = httpx2.ASGITransport(app=create_app(chat.ingest, token))
        reader = IngestReader("http://ingest", token, transport=transport)
        try:
            while await collect_events(chat.queue, reader):
                pass
            idle(chat)
            extractor = Extractor(
                url, reader, chat.protector, model, crm=crm, knowledge=knowledge, calls=calls
            )
            return await extractor.run(NOW)
        finally:
            await reader.aclose()

    return asyncio.run(once())


def idle(chat: Chat) -> None:
    chat.run("UPDATE core.extraction_pending SET last_activity_at = now() - interval '1 hour'")


def capture(chat: Chat, summary: str, feedback: Feedback = "wrong") -> bool:
    [ref] = [row["ref"] for row in chat.items() if row["summary"] == summary]
    with psycopg.connect(chat.url, row_factory=dict_row) as connection:
        return CorrectionStore(chat.url, chat.protector).record(
            connection, chat.scope, ref, feedback, "not a task"
        )


def correct(chat: Chat, summary: str, action: Action = Action.WRONG) -> None:
    """Press a button on an item, as the web page does."""
    feedback: dict[Action, Feedback] = {
        Action.WRONG: "wrong",
        Action.NOT_A_TASK: "not_a_task",
        Action.DONE: "done",
    }
    assert capture(chat, summary, feedback[action])
    chat.close(summary, action)


def expire(chat: Chat, role: str, sent: int) -> None:
    """Let one message pass its retention time."""
    chat.run(
        "UPDATE ingest.messages SET stored_at = now() - interval '91 days' WHERE sent_ts_ms = %s",
        sent,
    )
    assert expire_bodies(role, days=90, now=datetime.now(UTC)) == 1


def second(chat: Chat, *, group: bool = False, contact: str | None = None) -> Chat:
    """Another conversation in the same database."""
    other = Chat.__new__(Chat)
    other.__dict__.update(chat.__dict__)
    other.contact, other.stranger, other.group = contact or str(uuid4()), str(uuid4()), group
    other.external = f"synthetic-{uuid4().hex}" if group else other.contact
    other.scope = other.enable()
    return other


def test_corpus_items_and_candidates_are_stored(database_url: str, role: str) -> None:
    chat, model = Chat(database_url), Model()
    segments = [json.loads(line) for line in CORPUS.read_text().splitlines()[:80]]
    people = {who: str(uuid4()) for row in segments for who in row["participants"]}
    people["me"] = str(OWNER)
    scopes: dict[str, Chat] = {}
    sent: dict[str, tuple[str, int, UUID]]
    expected: list[tuple[str, UUID]] = []
    notes: set[UUID] = set()
    for row in segments:
        name, group = row["conversation_id"], row["conversation"]["type"] == "group"
        if name not in scopes:
            scopes[name] = second(chat, group=group, contact=people.get(name))
        scope, sent = scopes[name], {}
        scope.clock = int(datetime.fromisoformat(row["now"]).timestamp() * 1000)
        for message in row["messages"]:
            scope.clock += 1000
            body: dict[str, object] = {"timestamp": scope.clock, "message": message["text"]}
            if message.get("mentions_me"):
                body["mentions"] = [{"uuid": str(OWNER), "start": 0, "length": 1}]
            if "quote" in message:
                body["quote"] = {
                    "authorUuid": people[sent[message["quote"]][0]],
                    "id": sent[message["quote"]][1],
                }
            envelope = scope._envelope(
                people[message["from"]], {"dataMessage": scope._payload(body)}
            )
            stored_id = scope.ingest.ingest(envelope)
            assert stored_id is not None
            sent[message["mid"]] = (message["from"], scope.clock, stored_id)
        for item in row["expected"]["items"]:
            expected += [(item["kind"], sent[source][2]) for source in item["sources"]]
        notes |= {
            sent[source][2] for note in row["expected"]["knowledge"] for source in note["sources"]
        }
    while step(chat, role, model):
        pass
    assert chat.pending() == set()
    stored = chat.rows(
        "SELECT item.kind, link.message_id FROM crm.items item "
        "JOIN crm.item_sources link ON link.item_id = item.id"
    )
    assert len(expected) > 20 and len(notes) > 2
    found = {(row["kind"], row["message_id"]) for row in stored}
    assert (set(expected) - found, found - set(expected)) == (set(), set())
    cited = chat.rows("SELECT message_id FROM knowledge.candidate_sources")
    assert notes <= {row["message_id"] for row in cited}
    assert all(prompt["examples"] == [] for prompt in model.prompts)


def test_a_loop_is_opened_and_closed_as_the_worker_role(database_url: str, role: str) -> None:
    chat, model = Chat(database_url), Model()
    chat.them("Good morning")
    chat.me("Could you send the sample map?")
    assert step(chat, role, model) == 1
    chat.them("I sent the sample map.")
    assert step(chat, role, model) == 1
    [item] = chat.items()
    assert (item["kind"], item["status"], item["resolution"]) == ("waiting_on_them", "done", "auto")
    assert chat.pending() == set()


def test_a_correction_reaches_only_the_next_prompt_of_its_conversation(
    database_url: str, role: str
) -> None:
    chat, model = Chat(database_url), Model()
    source = chat.them("Could you send the pretend survey")
    assert step(chat, role, model) == 1
    correct(chat, "Could you send the pretend survey")
    # The same person in a group, and somebody else, never see it.
    group, other = second(chat, group=True, contact=chat.contact), second(chat)
    model.prompts.clear()
    for scope in (chat, group, other):
        scope.them("Can you water the plastic plant")
    assert step(chat, role, model) == 3
    shown = [prompt["examples"] for prompt in model.prompts]
    assert shown[1:] == [[], []] and shown[0] == [
        {
            "action": "wrong",
            "excerpt": "Could you send the pretend survey",
            "previous": "ask",
            "corrected": "not a task",
        }
    ]
    # Move the source out of the window: only the example still ties the new item to it.
    chat.run("UPDATE ingest.messages SET sent_at = sent_at - interval '5 days'")
    chat.them("Can you paint the cardboard fence")
    chat.them("We decided to use the synthetic fixture")
    model.prompts.clear()
    assert step(chat, role, model) == 1
    assert model.prompts[0]["examples"] and not model.prompts[0]["context"]
    # Feedback on that item still finds every revision it needs.
    correct(chat, "Can you paint the cardboard fence")

    chat.erase(source)
    model.prompts.clear()
    chat.them("Good morning")
    assert step(chat, role, model) == 1
    assert model.prompts[0]["examples"] == []
    assert chat.rows("SELECT 1 FROM crm.corrections") == []
    texts = {row["summary"] for row in chat.items() if row["conversation_id"] == chat.scope}
    assert texts == {"Source deleted"}
    assert chat.candidates() == [("", "retracted")]


def test_a_prompt_shows_only_the_decision_the_owner_has_now(database_url: str, role: str) -> None:
    chat, model = Chat(database_url), Model()
    survey = "Could you send the pretend survey"
    chat.them(survey)
    assert step(chat, role, model) == 1

    def shown() -> list[object]:
        model.prompts.clear()
        chat.them("Good morning")
        assert step(chat, role, model) == 1
        return [example["action"] for example in model.prompts[0]["examples"]]

    for action in (Action.WRONG, Action.NOT_A_TASK, Action.DONE, Action.WRONG, Action.DONE):
        correct(chat, survey, action)
        assert shown() == [action.value]
        chat.close(survey, Action.UNDO)
        assert shown() == []
        assert [item["summary"] for item in model.prompts[0]["open_items"]] == [survey]
    # The pipeline closing the item later does not restore what the owner took back.
    chat.run("UPDATE crm.items SET status = 'done', resolution = 'auto', closed_at = now()")
    assert shown() == []
    assert len(chat.rows("SELECT 1 FROM crm.corrections")) == 5


def test_an_expired_open_item_does_not_stop_later_corrections(database_url: str, role: str) -> None:
    chat, model = Chat(database_url), Model()
    survey, plant = "Could you send the pretend survey", "Can you water the plastic plant"
    old = chat.them(survey)
    assert step(chat, role, model) == 1
    expire(chat, role, old)
    recent = chat.them(plant)
    assert step(chat, role, model) == 1
    # The new item rests on the expired message, because the prompt showed the older item.
    assert chat.message(old) in {
        row["message_id"]
        for row in chat.rows(
            "SELECT link.message_id FROM crm.item_dependencies link "
            "JOIN crm.items item ON item.id = link.item_id WHERE item.summary = %s",
            plant,
        )
    }
    # An item that cites the expired message has no text left to learn from.
    assert not capture(chat, survey)
    correct(chat, plant)
    [stored] = chat.rows("SELECT source_message_ids FROM crm.corrections")
    assert set(stored["source_message_ids"]) == {chat.message(old), chat.message(recent)}

    # Only the example ties the next item to the corrected message.
    chat.run("UPDATE ingest.messages SET sent_at = sent_at - interval '5 days'")
    fence = "Can you paint the cardboard fence"
    chat.them(fence)
    chat.them("We decided to use the synthetic fixture")
    model.prompts.clear()
    assert step(chat, role, model) == 1
    [prompt] = model.prompts
    assert [example["excerpt"] for example in prompt["examples"]] == [plant]
    assert prompt["context"] == []
    correct(chat, fence)

    # The sender deletes the expired message while the model runs. Nothing may use it any more.
    corrections = CorrectionStore(chat.url, chat.protector)
    assert len(corrections.load(chat.scope)) == 2
    chat.them("Could you book the pretend room")
    model.before = lambda: chat.erase(old)
    items = len(chat.items())
    assert step(chat, role, model) == 0 and len(chat.items()) == items
    assert corrections.load(chat.scope) == [] and not capture(chat, fence)
    chat.collect()
    assert chat.rows("SELECT 1 FROM crm.corrections") == []
    assert {row["summary"] for row in chat.items()} == {"Source deleted"}
    assert chat.candidates() == [("", "retracted")]


def test_an_example_expires_with_the_message_it_quotes(database_url: str, role: str) -> None:
    chat, model = Chat(database_url), Model()
    old = chat.them("Could you send the pretend survey")
    assert step(chat, role, model) == 1
    recent = chat.them("Can you water the plastic plant")
    assert step(chat, role, model) == 1
    # The older message expires, and the owner decides before the worker has heard of it.
    expire(chat, role, old)
    correct(chat, "Can you water the plastic plant")
    chat.collect()
    corrections = CorrectionStore(chat.url, chat.protector)
    assert len(corrections.load(chat.scope)) == 1
    expire(chat, role, recent)
    assert corrections.load(chat.scope) == []
    chat.collect()
    assert chat.rows("SELECT 1 FROM crm.corrections") == []


def test_expired_text_leaves_its_items_open_to_a_later_reply(database_url: str, role: str) -> None:
    chat, model = Chat(database_url), Model()
    chat.them("Good morning")
    chat.me("Could you send the sample map?")
    chat.them("Could you send the pretend survey")
    assert step(chat, role, model) == 1
    correct(chat, "Could you send the pretend survey")
    chat.run("UPDATE ingest.messages SET stored_at = now() - interval '91 days'")
    assert expire_bodies(role, days=90, now=datetime.now(UTC)) == 3
    chat.them("I sent the sample map.")
    chat.them("We decided to use the synthetic fixture")
    model.prompts.clear()
    assert step(chat, role, model) == 1
    [prompt] = model.prompts
    assert prompt["examples"] == [] and prompt["context"] == []
    assert [item["status"] for item in chat.items()] == ["done", "dismissed"]
    assert len(chat.candidates()) == 1 and chat.pending() == set()


@pytest.mark.parametrize("change", ["edit", "erase", "disable", "close", "expire"])
def test_a_change_while_the_model_runs_stores_nothing_and_keeps_the_work(
    database_url: str, role: str, change: str
) -> None:
    chat, model = Chat(database_url), Model()
    source = chat.them("Could you send the pretend survey")
    chat.them("Could you book the pretend room")
    assert step(chat, role, model) == 1
    correct(chat, "Could you send the pretend survey")
    chat.run("UPDATE ingest.messages SET sent_at = sent_at - interval '5 days'")
    waiting = chat.message(chat.them("Can you water the plastic plant"))

    def interfere() -> None:
        model.before = lambda: None
        if change == "edit":
            chat.edit(source, "Could you send the budget")
        elif change == "erase":
            chat.erase(source)
        elif change == "disable":
            chat.ingest.disable(chat.scope)
        elif change == "expire":
            chat.run(
                "UPDATE ingest.messages SET stored_at = now() - interval '91 days' "
                "WHERE sent_at < (SELECT max(sent_at) FROM ingest.messages)"
            )
            assert expire_bodies(role, days=90, now=datetime.now(UTC)) == 2
        else:
            chat.close("Could you book the pretend room", Action.DONE)

    model.before = interfere
    items = len(chat.items())
    assert step(chat, role, model) == 0
    assert len(chat.items()) == items and waiting in chat.pending()
    if change == "disable":
        prompts = len(model.prompts)
        assert step(chat, role, model) == 0 and len(model.prompts) == prompts
        chat.enable()
    chat.retry()
    assert step(chat, role, model) == 1
    assert waiting not in chat.pending()
    assert chat.summaries()[-1] == ("Can you water the plastic plant", "open")


def test_a_provider_error_backs_off_and_loses_nothing(database_url: str, role: str) -> None:
    chat, model = Chat(database_url), Model()
    source = chat.message(chat.them("Could you send the pretend survey"))
    waits = []
    for attempt in (1, 2, 3):
        model.before = fail
        assert step(chat, role, model) == 0
        [row] = chat.rows(
            "SELECT message_id, attempts, lease_id, ready_at - now() AS wait "
            "FROM core.extraction_pending"
        )
        assert (row["message_id"], row["attempts"], row["lease_id"]) == (source, attempt, None)
        waits.append(round(row["wait"].total_seconds() / 60))
        # The model is not asked again before the delay has passed.
        asked = len(model.prompts)
        assert step(chat, role, model) == 0 and len(model.prompts) == asked
        chat.retry()
    assert waits == [1, 2, 4]
    assert chat.queue.backlog()[0].failed == 1 and chat.items() == []
    model.before = lambda: None
    assert step(chat, role, model) == 1
    assert chat.summaries() == [("Could you send the pretend survey", "open")]
    assert chat.pending() == set()


def test_one_failing_conversation_does_not_stop_another(database_url: str, role: str) -> None:
    chat, model = Chat(database_url), Model()
    other = second(chat)
    chat.them("Could you send the pretend survey")
    other.them("Could you book the pretend room")

    def once() -> None:
        model.before = lambda: None
        fail()

    model.before = once
    assert step(chat, role, model) == 1
    assert chat.summaries() == [("Could you book the pretend room", "open")]
    assert len(chat.pending()) == 1


def test_a_message_too_long_to_extract_does_not_hold_up_the_others(
    database_url: str, role: str
) -> None:
    chat, model = Chat(database_url), Model()
    asks = [f"Could you send survey {number}" for number in range(6)]
    for text in asks[:3]:
        chat.them(text)
    long = chat.message(chat.them("x" * 12_001))
    for text in asks[3:]:
        chat.them(text)
    # The pass that meets the long message alone puts only that one off.
    assert sum(step(chat, role, model) for _ in range(6)) >= 2
    assert sorted(chat.summaries()) == [(text, "open") for text in asks]
    assert chat.pending() == {long}
    assert chat.queue.backlog()[0].failed == 1


def test_a_batch_over_the_request_limit_is_split(database_url: str, role: str) -> None:
    chat, model = Chat(database_url), Model()
    # Half of them is fewer than an answer can hold, so each message is sent once.
    for number in range(18):
        chat.them(f"Could you send survey {number}" + " really" * 1500)
    runs = 0
    while step(chat, role, model):
        runs += 1
    assert runs > 1 and len(chat.items()) == 18 and chat.pending() == set()
    assert sum(len(prompt["new"]) for prompt in model.prompts) == 18


def test_more_requests_than_one_answer_can_hold_are_all_stored(
    database_url: str, role: str
) -> None:
    chat, model = Chat(database_url), Model()
    asks = [f"Could you send survey {number}" for number in range(20)]
    notes = [f"We decided to use fixture {number}" for number in range(12)]
    for text in asks + notes:
        chat.them(text)
    while step(chat, role, model):
        pass
    assert sorted(chat.summaries()) == sorted((text, "open") for text in asks)
    assert sorted(text for text, _ in chat.candidates()) == sorted(notes)
    assert chat.pending() == set()


def test_work_waits_for_the_crm_where_knowledge_is_off(database_url: str, role: str) -> None:
    chat, model = Chat(database_url, knowledge=False), Model()
    source = chat.message(chat.them("Could you send the pretend survey"))
    assert step(chat, role, model, crm=False) == 0
    assert step(chat, role, model, crm=False, knowledge=False) == 0
    [row] = chat.rows("SELECT message_id, attempts, lease_id FROM core.extraction_pending")
    assert row == {"message_id": source, "attempts": 0, "lease_id": None}
    assert model.prompts == []
    assert step(chat, role, model) == 1
    assert chat.summaries() == [("Could you send the pretend survey", "open")]
    assert chat.pending() == set()


@pytest.mark.parametrize("crm", [True, False])
def test_switching_one_consumer_off_leaves_the_other_extracting(
    database_url: str, role: str, crm: bool
) -> None:
    chat, model = Chat(database_url), Model()
    chat.them("Could you send the pretend survey")
    chat.them("We decided to use the synthetic fixture")
    assert step(chat, role, model, crm=crm, knowledge=not crm) == 1
    assert (len(chat.items()), len(chat.candidates())) == ((1, 0) if crm else (0, 1))
    assert chat.pending() == set()


def test_every_extraction_connection_has_the_shared_limits(
    database_url: str, role: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    chat, model = Chat(database_url), Model()
    chat.them("Could you send the pretend survey")
    connect, settings = psycopg.connect, []

    def record(url: str, **options: Any) -> Any:
        connection = connect(url, **options)
        if url == role:
            settings.append(connection.info.get_parameters())
        return connection

    monkeypatch.setattr(psycopg, "connect", record)
    assert step(chat, role, model) == 1
    # Calls left, ready, claim, open items, corrections, count and commit.
    assert len(settings) == 7
    for used in settings:
        assert {name: used.get(name) for name in LIMITS} == {
            name: str(value) for name, value in LIMITS.items()
        }


CREATE = "INSERT INTO crm.items (kind) VALUES ('ask')"
REVOKED = (
    CREATE,
    "INSERT INTO knowledge.candidates (kind) VALUES ('decision')",
    "SELECT summary FROM crm.items",
    "SELECT input_enc FROM crm.corrections",
    "SELECT author_key FROM ingest.messages",
    "SELECT 1 FROM ingest.conversations",
    "SELECT 1 FROM ingest.events",
    "SELECT crm.vip_waiting(gen_random_uuid(), '{}')",
    "UPDATE core.model_calls SET day = day, later_day = later_day",
)


def test_the_extraction_grants_are_narrow_and_removable(database_url: str, role: str) -> None:
    def denied(statement: str) -> bool:
        with psycopg.connect(role) as connection:
            try:
                connection.execute(statement.encode())
            except psycopg.errors.InsufficientPrivilege:
                return True
            except psycopg.Error:
                return False
        return False

    assert not any(denied(statement) for statement in REVOKED)
    never = (
        "INSERT INTO knowledge.notes (origin) VALUES ('web')",
        "INSERT INTO crm.corrections (action) VALUES ('wrong')",
        "INSERT INTO ingest.messages (channel) VALUES ('signal')",
        "UPDATE ingest.messages SET edited_at = now()",
        "UPDATE ingest.conversations SET enabled = true",
        "UPDATE ingest.conversations SET knowledge_enabled = true",
        "SELECT title FROM ingest.conversations",
        "SELECT 1 FROM ingest.identities",
        "SELECT 1 FROM ingest.contacts",
        "SELECT 1 FROM core.settings",
        "SELECT 1 FROM core.web_sessions",
        "SELECT 1 FROM relay.outbound",
        "DELETE FROM core.model_calls",
        "INSERT INTO core.model_calls DEFAULT VALUES",
        "DELETE FROM crm.items",
        "DELETE FROM knowledge.candidates",
        "UPDATE crm.items SET conversation_id = gen_random_uuid()",
    )
    assert [statement for statement in never if not denied(statement)] == []

    name = make_url(role).username
    assert name is not None
    grant(database_url, name, extraction=False)
    assert [statement for statement in REVOKED if not denied(statement)] == []
    # The scheduled jobs keep the rights they had before.
    assert not denied("SELECT id, status FROM crm.items FOR UPDATE")
    assert not denied("SELECT id, body_enc FROM ingest.messages")
    assert not denied("SELECT item_id, message_id FROM crm.item_sources")


def test_a_live_worker_leaves_ready_work_alone(
    database_url: str, role: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    chat = Chat(database_url)
    source = chat.message(chat.them("Could you send the pretend survey"))
    chat.collect()
    token = tmp_path / "token"
    token.write_text("synthetic\n")
    environment = {
        "RELANCE_DEPLOY_MODE": "live",
        "DATABASE_URL": role,
        "RELANCE_INGEST_ORIGIN": "http://ingest:8000",
        "RELANCE_INGEST_READ_TOKEN_FILE": str(token),
    }
    for key, value in environment.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("RELANCE_EXTRACTION", raising=False)
    with TestClient(worker_module.from_env()) as client:
        body = client.get("/healthz").json()
    assert body["extraction"] == {"dispatch": "disabled", "pending": 1}
    assert "extract" not in body["jobs"]
    [row] = chat.rows("SELECT message_id, attempts, lease_id FROM core.extraction_pending")
    assert row == {"message_id": source, "attempts": 0, "lease_id": None}
    assert chat.items() == []
    monkeypatch.setenv("RELANCE_EXTRACTION", "simulator")
    with pytest.raises(ValueError, match="only in the simulator"):
        worker_module.from_env()
