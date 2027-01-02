"""Follow-up lists and their commands on PostgreSQL, as the restricted relay and web roles."""

import os
import re
import secrets
import time
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from functools import partial
from typing import Any
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import psycopg
import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient
from psycopg import sql
from sqlalchemy.engine import make_url

from relance.crm.people import Profile
from relance.db.fields import FieldProtector
from relance.db.limits import LIMITS
from relance.db.migrate import migrate
from relance.deploy import GRANTS
from relance.ingest.identity import ContactBook
from relance.ingest.store import IngestStore
from relance.relay.actions import CommandRunner
from relance.relay.commands import Command, Verb
from relance.relay.follow_ups import read
from relance.relay.highlights import Composer, Rules
from relance.relay.store import Draft, RelayStore
from relance.web.auth import Sessions
from relance.web.browser import SESSION, create_app
from relance.web.contacts import Contacts

OWNER = UUID("00000000-0000-4000-8000-000000000001")
START = datetime(2026, 3, 1, 12, tzinfo=UTC)
NOW = datetime(2026, 3, 20, 12, tzinfo=UTC)
ORIGIN = "https://relance.example"
UTC_ZONE = ZoneInfo("UTC")


@dataclass
class World:
    admin: str
    web: str
    relay: str

    def __post_init__(self) -> None:
        self.protector = FieldProtector(secrets.token_bytes(32))
        self.ingest = IngestStore(self.admin, self.protector, OWNER)
        self.runner = CommandRunner(self.relay, ORIGIN, clock=lambda: NOW)

    def rows(self, query: str, *values: object) -> list[tuple[Any, ...]]:
        with psycopg.connect(self.admin) as connection:
            cursor = connection.execute(query, values)
            return cursor.fetchall() if cursor.description else []

    def person(self, name: str) -> str:
        who = str(uuid4())
        self.ingest.enable(who, "direct", name)
        return who

    def say(self, who: str, hours: float, *, mine: bool = False, name: str = "") -> int:
        stamp = int((START + timedelta(hours=hours)).timestamp() * 1000)
        payload = {"timestamp": stamp, "message": "canary body text"}
        if mine:
            sent = {"destinationUuid": who, **payload}
            envelope = {"sourceUuid": str(OWNER), "syncMessage": {"sentMessage": sent}}
        else:
            envelope = {"sourceUuid": who, "sourceName": name, "dataMessage": payload}
        assert self.ingest.ingest(envelope)
        return stamp

    def react(self, who: str, target: int, hours: float) -> None:
        sent = {
            "destinationUuid": who,
            "timestamp": int((START + timedelta(hours=hours)).timestamp() * 1000),
            "reaction": {
                "emoji": "👍",
                "targetAuthorUuid": who,
                "targetSentTimestamp": target,
                "isRemove": False,
            },
        }
        self.ingest.ingest({"sourceUuid": str(OWNER), "syncMessage": {"sentMessage": sent}})

    def contact(self, who: str) -> UUID:
        found = self.rows("SELECT contact_id FROM ingest.identities WHERE value = %s", who)
        return UUID(str(found[0][0]))

    def run(self, verb: Verb, ref: int | None = None, written: datetime = NOW) -> str:
        return self.runner.run(Command(verb, ref=ref, written=written), ()).text

    def number(self, name: str) -> int:
        found = re.search(rf"^(\d+)\. {name}\b", self.run(Verb.PEOPLE), re.MULTILINE)
        assert found, name
        return int(found[1])


@pytest.fixture
def world() -> Iterator[World]:
    admin_url = os.environ["DATABASE_URL"]
    suffix, password = uuid4().hex[:12], secrets.token_hex(16)
    name = f"relance_follow_{suffix}"
    logins = {role: f"follow_{role}_{suffix}" for role in ("web", "relay")}
    with psycopg.connect(admin_url, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        for login in logins.values():
            admin.execute(
                sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                    sql.Identifier(login), sql.Literal(password)
                )
            )
        url = make_url(admin_url).set(database=name)
        try:
            database = url.render_as_string(hide_password=False)
            migrate(database)
            with psycopg.connect(database) as connection:
                for role, login in logins.items():
                    for statement in GRANTS:
                        targets = re.split(r" (?:TO|FROM) ", statement)[-1]
                        if f"relance_{role}" in targets.split(", ") and "compose_" not in statement:
                            grant = f"{statement.removesuffix(targets)}{login}"
                            connection.execute(grant.encode())
            urls = {
                role: url.set(username=login, password=password).render_as_string(
                    hide_password=False
                )
                for role, login in logins.items()
            }
            yield World(database, urls["web"], urls["relay"])
        finally:
            admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))
            for login in logins.values():
                admin.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(login)))


def test_waiting_ends_with_a_message_a_reaction_or_skip_until_they_write_again(
    world: World,
) -> None:
    dana, robin, sam = (world.person(n) for n in ("a", "b", "c"))
    world.say(dana, 0, name="Dana Example")
    closer = world.say(robin, 1, name="Robin Sample")
    world.say(sam, 2, name="Sam Sample")
    text = world.run(Verb.PEOPLE)
    assert [text.index(n) for n in ("Sam", "Robin", "Dana")] == sorted(
        text.index(n) for n in ("Sam", "Robin", "Dana")
    )
    assert "canary" not in text and f"{ORIGIN}/p/" in text
    numbers = {name: world.number(name) for name in ("Dana", "Robin", "Sam")}

    world.react(robin, closer, 3)
    world.say(sam, 4, mine=True)
    text = world.run(Verb.PEOPLE)
    assert "Robin" not in text and "Sam" not in text

    assert "No reply needed for Dana Example" in world.run(Verb.SKIP, numbers["Dana"])
    assert world.run(Verb.PEOPLE) == "No one is waiting on you, and no one is due."
    assert "is not waiting on a reply or due" in world.run(Verb.SKIP, numbers["Dana"])
    assert "no person 999" in world.run(Verb.SKIP, 999)

    world.say(dana, 50, name="Dana Example")
    assert world.number("Dana") == numbers["Dana"]
    # A skip written before their newest message does not cover it.
    assert "wrote after you sent that" in world.run(Verb.SKIP, numbers["Dana"], START)
    assert "Dana" in world.run(Verb.PEOPLE)
    assert world.rows("SELECT action FROM core.audit_log WHERE action = 'command.skip'")


def test_a_tier_from_the_phone_keeps_the_profile_and_makes_them_due(world: World) -> None:
    dana, other = world.person("a"), world.person("b")
    world.say(dana, 0, name="Dana Example")
    world.say(other, 1, name="Dana Other")
    kept, merged = world.contact(dana), world.contact(other)
    world.rows(
        "INSERT INTO crm.contact_profiles (contact_id, company, notes) "
        "VALUES (%s, 'Example Works', 'invented')",
        merged,
    )
    ContactBook(world.admin).merge(merged, kept)
    number = world.number("Dana")
    assert world.run(Verb.KEY, number) == "Dana Example is now Key. Reach out every 30 days."
    assert world.rows(
        "SELECT tier, company, notes FROM crm.contact_profiles WHERE contact_id = %s", kept
    ) == [(1, "Example Works", "invented")]
    assert "is now Casual" in world.run(Verb.CASUAL, number)
    assert "is now Important" in world.run(Verb.IMPORTANT, number)
    assert world.run(Verb.KEY, number).startswith("Dana Example is now Key.")
    assert "no person 999" in world.run(Verb.CASUAL, 999)
    assert {action for (action,) in world.rows("SELECT action FROM core.audit_log")} >= {
        "command.people",
        "command.key",
        "command.important",
        "command.casual",
    }

    # Answered, so nothing waits; a tier alone makes them due after its days.
    world.say(dana, 2, mine=True)
    assert "No one" in world.run(Verb.PEOPLE)
    later = CommandRunner(world.relay, ORIGIN, clock=lambda: NOW + timedelta(days=60))
    text = later.run(Command(Verb.PEOPLE, written=NOW), ()).text
    assert f"{number}. Dana Example (Key)" in text and "overdue" in text


def test_ignored_people_are_left_out_and_the_relay_cannot_read_tables(world: World) -> None:
    dana = world.person("a")
    world.say(dana, 0, name="Dana Example")
    world.rows(
        "INSERT INTO crm.contact_prefs (contact_id, ignored) VALUES (%s, true)",
        world.contact(dana),
    )
    assert "No one" in world.run(Verb.PEOPLE)
    for table in ("crm.follow_ups", "crm.contact_profiles", "ingest.messages"):
        with (
            psycopg.connect(world.relay) as connection,
            pytest.raises(psycopg.errors.InsufficientPrivilege),
        ):
            connection.execute(f"SELECT * FROM {table}".encode())  # noqa: S608


def test_the_digest_and_the_web_pages_agree(world: World) -> None:
    dana = world.person("a")
    world.say(dana, 0, name="Dana Example")
    composer = Composer(Rules(UTC_ZONE), ORIGIN, 1700)
    claimed = RelayStore(world.relay).claim_highlight(
        "digest",
        "2026-03-20",
        now=NOW,
        since=NOW - timedelta(days=36500),
        day_start=NOW.replace(hour=0),
        cap=12,
        compose=lambda seen, people: composer.compose("digest", NOW, seen, people),
        follow=lambda connection: read(connection, NOW),
    )
    assert claimed is not None
    [number] = re.findall(rf"{ORIGIN}/p/(\d+)", claimed[1].text)

    sessions = Sessions(world.web, PasswordHasher().hash(secrets.token_urlsafe(32)))
    token = sessions.create()
    views = Contacts(clock=lambda: NOW)
    client = TestClient(
        create_app(
            IngestStore(world.web, world.protector, OWNER),
            sessions,
            None,  # type: ignore[arg-type]
            ["relance.example.test"],
            contacts=views,
        ),
        base_url="https://relance.example.test",
        follow_redirects=False,
    )
    assert client.get(f"/p/{number}").status_code == 303  # To sign in.
    client.cookies.set(SESSION, token, domain="relance.example.test")
    assert "Dana Example" in client.get(f"/p/{number}").text
    assert client.get("/p/999").status_code == 404
    assert "Dana Example" in client.get("/contacts?show=waiting").text
    assert world.run(Verb.SKIP, int(number)).startswith("No reply needed")
    assert "No one to show" in client.get("/contacts?show=waiting").text

    contact = world.contact(dana)
    sessions.authorized_write(token, lambda tx: views.save_profile(tx, contact, Profile(tier=3)))
    rows = sessions.authorized_read(token, lambda tx: views.render_index(tx, lambda r: r))
    assert rows[0].due is not None and rows[0].due > NOW.date() + timedelta(days=100)


def test_the_wait_starts_at_the_first_message_left_unanswered(world: World) -> None:
    dana = world.person("a")
    world.say(dana, 0, name="Dana Example")
    world.say(dana, 455, name="Dana Example")  # An hour before now.
    assert "19 days waiting" in world.run(Verb.PEOPLE)
    world.say(dana, 24, mine=True)
    world.say(dana, 120, name="Dana Example")
    assert "14 days waiting" in world.run(Verb.PEOPLE)
    answered = world.say(dana, 144, name="Dana Example")
    world.react(dana, answered, 145)
    world.say(dana, 240, name="Dana Example")
    assert "9 days waiting" in world.run(Verb.PEOPLE)


def test_someone_with_no_enabled_chat_is_on_the_web_and_in_no_list(world: World) -> None:
    dana = world.person("a")
    world.say(dana, 0, name="Dana Example")
    contact = world.contact(dana)
    number = world.number("Dana")
    world.run(Verb.KEY, number)
    world.rows("UPDATE ingest.conversations SET enabled = false RETURNING id")
    assert world.run(Verb.PEOPLE) == "No one is waiting on you, and no one is due."
    assert "no person" in world.run(Verb.SKIP, number)
    assert "no person" in world.run(Verb.CASUAL, number)
    sessions = Sessions(world.web, PasswordHasher().hash(secrets.token_urlsafe(32)))
    views = Contacts(clock=lambda: NOW)
    rows = sessions.authorized_read(
        sessions.create(), lambda tx: views.render_index(tx, lambda found: found)
    )
    assert [person.id for person in rows] == [contact]


def test_skip_puts_off_someone_due_by_one_cadence_on_the_pages_too(world: World) -> None:
    dana = world.person("a")
    world.say(dana, 0, name="Dana Example")
    world.say(dana, 1, mine=True)
    contact = world.contact(dana)
    world.rows("INSERT INTO crm.contact_profiles (contact_id, tier) VALUES (%s, 3)", contact)
    world.rows("UPDATE crm.contact_profiles SET cadence_days = 7 RETURNING tier")
    number = world.number("Dana")
    assert world.run(Verb.SKIP, number) == (
        "Put off. Dana Example will be on the reach out list again on 27 Mar 2026."
    )
    assert "No one" in world.run(Verb.PEOPLE)
    assert "not waiting on a reply or due" in world.run(Verb.SKIP, number)

    sessions = Sessions(world.web, PasswordHasher().hash(secrets.token_urlsafe(32)))
    token = sessions.create()
    views = Contacts(clock=lambda: NOW)

    def due() -> tuple[object, object]:
        listed = sessions.authorized_read(
            token, lambda tx: views.render_index(tx, lambda found: found[0].due)
        )
        page = sessions.authorized_read(
            token, lambda tx: views.render(tx, contact, lambda found: found.facts.due)
        )
        return listed, page

    assert due() == (date(2026, 3, 27), date(2026, 3, 27))
    # Saving notes keeps the put-off; a new number of days replaces it.
    for profile, expected in (
        (Profile(tier=3, cadence_days=7, notes="invented"), date(2026, 3, 27)),
        (Profile(tier=3, cadence_days=10), date(2026, 3, 11)),
    ):
        sessions.authorized_write(
            token, partial(views.save_profile, contact=contact, profile=profile)
        )
        assert due() == (expected, expected)
    assert "will be on the reach out list again on 30 Mar 2026" in world.run(Verb.SKIP, number)
    world.run(Verb.KEY, number)
    assert "Dana Example (Key)" in world.run(Verb.PEOPLE)


def test_a_disabled_direct_chat_is_not_made_reachable_by_a_group(world: World) -> None:
    dana = world.person("a")
    world.ingest.enable("team", "group", "Team")
    world.say(dana, 0, name="Dana Example")
    stamp = int((START + timedelta(hours=1)).timestamp() * 1000)
    info = {"groupId": "team", "type": "DELIVER"}
    message = {"timestamp": stamp, "message": "canary", "groupInfo": info}
    assert world.ingest.ingest({"sourceUuid": dana, "dataMessage": message})
    number = world.number("Dana")
    world.run(Verb.KEY, number)
    world.rows("UPDATE ingest.conversations SET enabled = false WHERE type = 'direct' RETURNING id")
    assert world.run(Verb.PEOPLE) == "No one is waiting on you, and no one is due."
    assert "no person" in world.run(Verb.SKIP, number)


def test_a_merge_keeps_skip_and_put_off_and_the_undo_gives_them_back(world: World) -> None:
    dana, other, robin, second = (world.person(n) for n in "abcd")
    # Dana is waiting; Robin was answered long ago and has a tier, so is due.
    world.say(dana, 0, name="Dana Example")
    world.say(other, -5000, name="Dana Other")
    world.say(other, -4999, mine=True)
    world.say(robin, -5000, name="Robin Sample")
    world.say(robin, -4999, mine=True)
    world.say(second, -5000, name="Robin Other")
    world.say(second, -4999, mine=True)
    kept = world.contact(robin)
    world.rows(
        "INSERT INTO crm.contact_profiles (contact_id, tier, cadence_days) VALUES (%s, 3, 14)",
        kept,
    )
    waiting, due = world.number("Dana Example"), world.number("Robin Sample")
    world.run(Verb.SKIP, waiting)
    assert "again on 3 Apr 2026" in world.run(Verb.SKIP, due)

    book = ContactBook(world.admin)
    merges = [
        book.merge(world.contact(dana), world.contact(other)),
        book.merge(kept, world.contact(second)),
    ]
    assert world.run(Verb.PEOPLE) == "No one is waiting on you, and no one is due."

    # The profile is inherited now. Editing its notes on the page keeps the put-off.
    sessions = Sessions(world.web, PasswordHasher().hash(secrets.token_urlsafe(32)))
    token = sessions.create()
    views = Contacts(clock=lambda: NOW)
    merged = world.contact(second)
    notes = Profile(tier=3, cadence_days=14, notes="invented")
    sessions.authorized_write(token, partial(views.save_profile, contact=merged, profile=notes))
    assert "No one" in world.run(Verb.PEOPLE)

    for merge in reversed(merges):
        book.undo(merge)
    # The page was saved on the record that remained, which keeps that profile; the one merged
    # away has its put-off back.
    assert "Robin Sample" not in world.run(Verb.PEOPLE)
    assert "Dana" not in world.run(Verb.PEOPLE)
    assert world.rows("SELECT later_on FROM crm.follow_ups WHERE ref = %s", due) == [
        (date(2026, 4, 3),)
    ]

    # A new cadence on the merged record ends a put-off kept by the one merged away.
    book.merge(kept, merged)
    sessions.authorized_write(
        token, partial(views.save_profile, contact=merged, profile=Profile(tier=1))
    )
    assert world.rows("SELECT later_on FROM crm.follow_ups WHERE ref = %s", due) == [(None,)]
    assert "Robin" in world.run(Verb.PEOPLE)


def test_a_digest_goes_out_when_the_lists_cannot_be_read(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    def slow(connection: psycopg.Connection) -> None:
        connection.execute("SET LOCAL statement_timeout = 10")
        connection.execute("SELECT pg_sleep(1)")

    claimed = RelayStore(world.relay).claim_highlight(
        "digest",
        "2026-03-20",
        now=NOW,
        since=NOW - timedelta(days=36500),
        day_start=NOW.replace(hour=0),
        cap=12,
        compose=lambda seen, people=None: Draft("Digest without people"),
        follow=slow,
    )
    assert claimed is not None and claimed[1].text == "Digest without people"
    assert world.rows("SELECT key FROM relay.highlights") == [("2026-03-20",)]
    assert "follow_ups_failed error=QueryCanceled" in caplog.messages


def test_the_lists_are_read_well_within_the_statement_timeout(world: World) -> None:
    """300,000 direct messages and 1,100 contacts, as the relay, which allows five seconds."""
    with psycopg.connect(world.admin) as connection:
        connection.execute("""
            CREATE TEMP TABLE many ON COMMIT DROP AS
            SELECT n, gen_random_uuid() AS contact, gen_random_uuid() AS identity,
                   gen_random_uuid() AS chat
              FROM generate_series(1, 1100) n;
            INSERT INTO ingest.contacts (id, display_name)
            SELECT contact, 'Fictive ' || n FROM many;
            INSERT INTO ingest.identities (id, contact_id, channel, kind, value)
            SELECT identity, contact, 'signal', 'aci', 'synthetic-' || n FROM many;
            INSERT INTO ingest.conversations (id, channel, external_id, type, title, enabled)
            SELECT chat, 'signal', 'synthetic-' || n, 'direct', 'Fictive', true FROM many;
            INSERT INTO ingest.messages (id, conversation_id, channel, from_me,
                author_identity_id, author_key, sent_ts_ms, sent_at, kind, body_enc,
                writer_revision)
            SELECT gen_random_uuid(), chat, 'signal', i % 2 = 0,
                   CASE WHEN i % 2 = 1 THEN identity END,
                   CASE WHEN i % 2 = 1 THEN identity::text ELSE 'me' END,
                   i, timestamptz '2025-01-01' + i * interval '1 hour', 'text', 'synthetic', 4
              FROM many, generate_series(1, 273) i;
            INSERT INTO ingest.reactions (message_id, author_key, emoji, reacted_at)
            SELECT id, 'me', '+', sent_at FROM ingest.messages WHERE sent_ts_ms = 3;
            INSERT INTO crm.contact_profiles (contact_id, tier)
            SELECT contact, 1 + n % 3 FROM many;
        """)
    with psycopg.connect(world.admin, autocommit=True) as connection:
        connection.execute("ANALYZE")
    with psycopg.connect(world.relay, **LIMITS) as connection:
        began = time.monotonic()
        people = read(connection, NOW)
        elapsed = time.monotonic() - began
    print(f"follow-ups over 300,300 messages: {elapsed:.2f}s")
    assert len(people.waiting) == 1100
    assert elapsed < 5
