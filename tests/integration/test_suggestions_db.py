"""`write N` and "Suggest a message" as the restricted relay, web and worker roles.

All data is fictional.
"""

import asyncio
import json
import secrets
from collections.abc import Callable, Iterator
from typing import Any

import httpx2
import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo
from test_follow_ups_db import NOW, ORIGIN, OWNER, World, world  # noqa: F401 - the fixture
from test_lanes_db import Site

from relance.deploy import worker_grants
from relance.extraction.fake import FakeLLM
from relance.extraction.reader import IngestReader
from relance.extraction.suggestions import simulated
from relance.ingest.app import create_app as create_ingest
from relance.ingest.identity import ContactBook
from relance.ingest.retention import prune_drafts, record_writing
from relance.relay.actions import CommandRunner
from relance.relay.commands import Command, Verb
from relance.relay.drafts import deliver_suggestion
from relance.relay.service import TAG, Relay
from relance.relay.store import RelayStore

OWED = "Sorry for the slow reply. I will get back to you properly soon."
HEAD = f"{TAG}Suggested message for Dana Example, for you to edit and send yourself:\n"
NOTHING = f"{TAG}No suggestion for Dana Example. Check the chat, then ask again."


class Desk:
    def __init__(self, given: World, worker: str) -> None:
        self.world, self.worker, self.calls = given, worker, 1000
        self.facts: list[dict[str, Any]] = []
        self.dana = given.person("a")
        given.say(self.dana, 0, name="Dana Example")
        given.say(self.dana, 1, mine=True)
        given.say(self.dana, 2, name="Dana Example")
        self.contact = given.contact(self.dana)
        self.ref = given.number("Dana")
        record_writing(worker, True)
        given.runner = CommandRunner(given.relay, ORIGIN, drafts=True, clock=lambda: NOW)

    def ask(self) -> str:
        return self.world.run(Verb.WRITE, self.ref)

    def write(self) -> int:
        async def once() -> int:
            token = secrets.token_hex(24)
            transport = httpx2.ASGITransport(app=create_ingest(self.world.ingest, token))
            reader = IngestReader("http://ingest", token, transport=transport)
            try:
                return await simulated(self.worker, reader, calls=self.calls).run()
            finally:
                await reader.aclose()

        return asyncio.run(once())

    def deliver(self) -> list[str]:
        """What a new relay sends. Every request goes to the self chat and holds only text."""
        sent: list[str] = []

        def gateway(request: httpx2.Request) -> httpx2.Response:
            assert request.url.path == "/self-message"
            body = json.loads(request.content)
            assert body.keys() == {"text"}
            sent.append(body["text"])
            return httpx2.Response(200, json={"timestamp": 1_000_000 + len(sent)})

        async def every() -> None:
            async with httpx2.AsyncClient(
                transport=httpx2.MockTransport(gateway), base_url="http://gateway"
            ) as client:
                store = RelayStore(self.world.relay)
                relay = Relay(store, client, "token", OWNER)
                while await deliver_suggestion(relay, store):
                    pass

        asyncio.run(every())
        return sent

    def pending(self) -> list[tuple[Any, ...]]:
        return self.world.rows("SELECT done, body FROM relay.suggestions")


@pytest.fixture
def desk(world: World, monkeypatch: pytest.MonkeyPatch) -> Iterator[Desk]:  # noqa: F811
    role, password = f"suggest_worker_{secrets.token_hex(6)}", secrets.token_hex(16)
    with psycopg.connect(world.admin) as connection:
        connection.execute(
            sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                sql.Identifier(role), sql.Literal(password)
            )
        )
        for statement in worker_grants(extraction=True):
            if "relance_worker" in statement and "compose_" not in statement:
                connection.execute(statement.replace("relance_worker", role).encode())
    desk = Desk(world, make_conninfo(world.admin, user=role, password=password))
    original = FakeLLM.suggest

    async def suggest(model: FakeLLM, facts: dict[str, Any]) -> object:
        desk.facts.append(facts)
        return await original(model, facts)

    monkeypatch.setattr(FakeLLM, "suggest", suggest)
    try:
        yield desk
    finally:
        with psycopg.connect(world.admin) as connection:
            connection.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(role)))
            connection.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(role)))


def test_write_n_puts_one_suggestion_in_note_to_self(desk: Desk) -> None:
    desk.world.rows(
        "INSERT INTO crm.contact_profiles (contact_id, met, they_help, i_help) "
        "VALUES (%s, 'A fictional fair', 'intros', '')",
        desk.contact,
    )
    assert desk.ask() == "Writing a suggested message for Dana Example."
    assert desk.ask() == "Already writing a suggestion for Dana Example."
    assert desk.pending() == [(False, None)] and desk.deliver() == []
    assert desk.write() == 1 and desk.write() == 0
    [facts] = desk.facts
    assert facts == {
        "situation": "reply_owed",
        "my_notes": {"how_we_met": "A fictional fair", "how_they_could_help_me": "intros"},
        "messages": [
            {"from": "them", "text": "canary body text"},
            {"from": "me", "text": "canary body text"},
            {"from": "them", "text": "canary body text"},
        ],
    }
    assert desk.deliver() == [HEAD + OWED]
    assert desk.pending() == [] and desk.deliver() == []
    assert desk.world.rows("SELECT 1 FROM core.audit_log WHERE action = 'command.write'")


def test_only_the_newest_enabled_direct_chat_is_read(desk: Desk) -> None:
    desk.world.say(desk.dana, 3, mine=True)
    desk.ask()
    [(sources,)] = desk.world.rows("SELECT cardinality(sources) FROM relay.suggestions")
    assert sources == 4
    assert desk.write() == 1 and desk.facts[0]["situation"] == "check_in"


def test_no_chat_no_person_and_no_model_are_answered_plainly(desk: Desk) -> None:
    assert desk.world.run(Verb.WRITE, 999) == "There is no person 999. Send people for the list."
    off = CommandRunner(desk.world.relay, ORIGIN, clock=lambda: NOW)
    assert off.run(Command(Verb.WRITE, ref=desk.ref, written=NOW), ()).text == (
        "Suggestions are unavailable: they are switched off."
    )
    desk.world.ingest.disable(
        desk.world.rows("SELECT id FROM ingest.conversations WHERE enabled")[0][0]
    )
    assert "no messages in a direct chat" in desk.ask() or "no person" in desk.ask()
    assert desk.pending() == []


def disable(desk: Desk) -> None:
    [(chat,)] = desk.world.rows("SELECT id FROM ingest.conversations WHERE enabled")
    desk.world.ingest.disable(chat)


def merge(desk: Desk) -> None:
    other = desk.world.person("b")
    desk.world.say(other, 3, name="Dana Other")
    ContactBook(desk.world.admin).merge(desk.contact, desk.world.contact(other))


CHANGES: dict[str, Callable[[Desk], object]] = {
    "disabled": disable,
    "merged": merge,
    "edited": lambda desk: desk.world.rows("UPDATE ingest.messages SET edited_at = now()"),
    "erased": lambda desk: desk.world.rows(
        "UPDATE ingest.messages SET body_enc = NULL, erased_reason = 'remote' WHERE NOT from_me"
    ),
    "timed out": lambda desk: desk.world.rows("UPDATE relay.suggestions SET expires_at = now()"),
}


@pytest.mark.parametrize("written", [False, True])
@pytest.mark.parametrize("change", CHANGES)
def test_a_change_after_the_request_yields_no_suggestion(
    desk: Desk, change: str, written: bool
) -> None:
    desk.ask()
    if written:
        assert desk.write() == 1
    CHANGES[change](desk)
    assert desk.write() == 0
    assert desk.deliver() == [NOTHING] and desk.pending() == []


def test_the_cleanup_clears_text_that_may_no_longer_be_sent(desk: Desk) -> None:
    desk.ask()
    desk.write()
    disable(desk)
    assert prune_drafts(desk.worker) == 1 and desk.pending() == [(True, None)]


def test_a_purge_removes_the_request_at_once(desk: Desk) -> None:
    desk.ask()
    desk.write()
    desk.world.rows(
        "SELECT core.web_request_purge('contact', %s, seen) "
        "FROM core.web_purge_scope('contact', %s)",
        desk.contact,
        desk.contact,
    )
    assert desk.pending() == [] and desk.deliver() == []


def test_the_daily_limit_is_answered_with_the_reason(desk: Desk) -> None:
    desk.world.rows("UPDATE core.model_calls SET day = current_date, calls = 10")
    desk.calls = 10
    desk.ask()
    assert desk.write() == 1 and desk.facts == []
    assert desk.deliver() == [
        f"{TAG}No suggestion for Dana Example: today's model calls are used up. Ask again tomorrow."
    ]


def test_the_button_only_queues_and_says_what_happened(desk: Desk) -> None:
    site = Site(desk.world)

    def press() -> str:
        response = site.client.post(
            f"/contacts/{desk.contact}/suggest",
            data={"csrf": site.sessions.csrf(site.token)},
        )
        assert response.status_code == 303
        return site.get(response.headers["location"])

    record_writing(desk.worker, False)
    assert "Suggestions are switched off" in press() and desk.pending() == []
    assert desk.ask() == "Suggestions are unavailable: they are switched off."
    assert desk.pending() == []
    record_writing(desk.worker, True)
    assert "It will arrive in your Note to Self" in press()
    assert "already being written" in press()
    assert desk.write() == 1 and desk.deliver() == [HEAD + OWED]
    disable(desk)
    page = site.client.post(
        f"/contacts/{desk.contact}/suggest", data={"csrf": site.sessions.csrf(site.token)}
    )
    assert page.status_code in {303, 404} and desk.pending() == []


def test_the_saved_profile_reaches_neither_relay_nor_web_role(desk: Desk) -> None:
    desk.ask()
    for url in (desk.world.relay, desk.world.web):
        for statement in (
            "SELECT * FROM relay.suggestions",
            "SELECT * FROM relay.waiting_suggestions()",
            "SELECT relay.finish_suggestion(gen_random_uuid(), 'Example')",
        ):
            with (
                psycopg.connect(url) as connection,
                pytest.raises(psycopg.errors.InsufficientPrivilege),
            ):
                connection.execute(statement.encode())
    with (
        psycopg.connect(desk.world.web) as connection,
        pytest.raises(psycopg.errors.InsufficientPrivilege),
    ):
        connection.execute("SELECT * FROM relay.take_suggestion()")


def test_the_number_of_a_record_merged_away_names_nobody(desk: Desk) -> None:
    other = desk.world.person("b")
    desk.world.say(other, 3, name="Dana Other")
    ContactBook(desk.world.admin).merge(desk.contact, desk.world.contact(other))
    assert desk.ask() == f"There is no person {desk.ref}. Send people for the list."
    assert desk.pending() == []


def test_requests_are_written_one_at_a_time_and_expired_ones_drop_out(desk: Desk) -> None:
    for who in ("b", "c"):
        person = desk.world.person(who)
        desk.world.say(person, 3, name=f"Robin {who}")
        desk.world.rows("SELECT crm.web_request_suggestion(%s)", desk.world.contact(person))
    desk.ask()
    assert desk.write() == 1
    assert sorted(done for done, _ in desk.pending()) == [False, False, True]
    desk.world.rows("UPDATE relay.suggestions SET expires_at = now() WHERE NOT done")
    assert desk.write() == 0 and len(desk.facts) == 1
