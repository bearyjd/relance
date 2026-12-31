"""People pages on PostgreSQL as the web role: facts, profiles, merges and purge."""

import os
import re
import secrets
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any
from uuid import UUID, uuid4

import psycopg
import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient
from psycopg import sql
from psycopg.rows import dict_row
from sqlalchemy.engine import make_url

from relance.crm.items import ItemStore
from relance.crm.people import FIELDS, Person, Profile
from relance.db.fields import FieldProtector
from relance.db.migrate import migrate
from relance.deploy import GRANTS
from relance.ingest.identity import ContactBook
from relance.ingest.store import IngestStore
from relance.web.auth import Sessions
from relance.web.browser import SESSION, create_app
from relance.web.contacts import ContactPage, Contacts, ContactUnavailable
from relance.web.item_views import ItemViews

OWNER = UUID("00000000-0000-4000-8000-000000000001")
START = int(datetime(2026, 3, 1, 12, tzinfo=UTC).timestamp() * 1000)
HOUR = 3_600_000
NOW = datetime(2026, 3, 20, 12, tzinfo=UTC)


@dataclass
class World:
    admin: str
    web: str
    protector: FieldProtector

    def __post_init__(self) -> None:
        self.ingest = IngestStore(self.admin, self.protector, OWNER)
        self.views = Contacts(IngestStore(self.web, self.protector, OWNER), clock=lambda: NOW)
        self.sessions = Sessions(self.web, PasswordHasher().hash(secrets.token_urlsafe(32)))
        self.token = self.sessions.create()

    def rows(self, query: str, *values: object) -> list[tuple[Any, ...]]:
        with psycopg.connect(self.admin) as connection:
            cursor = connection.execute(query, values)
            return cursor.fetchall() if cursor.description else []

    def say(self, who: str, hours: int, body: str, *, mine: bool = False, group: str = "") -> None:
        stamp = START + hours * HOUR
        payload: dict[str, Any] = {"timestamp": stamp, "message": body}
        if group:
            payload["groupInfo"] = {"groupId": group, "type": "DELIVER"}
        if mine:
            sent = {"destinationUuid": who, **payload}
            envelope = {"sourceUuid": str(OWNER), "syncMessage": {"sentMessage": sent}}
        else:
            envelope = {
                "sourceUuid": who,
                "sourceName": f"Example {who[:4]}",
                "dataMessage": payload,
            }
        assert self.ingest.ingest(envelope)

    def contact(self, who: str) -> UUID:
        found = self.rows("SELECT contact_id FROM ingest.identities WHERE value = %s", who)
        return UUID(str(found[0][0]))

    def people(self) -> dict[UUID, Person]:
        rows = self.sessions.authorized_read(
            self.token, lambda tx: self.views.render_index(tx, lambda rows: rows)
        )
        return {person.id: person for person in rows}

    def page(self, contact: UUID) -> ContactPage:
        return self.sessions.authorized_read(
            self.token, lambda tx: self.views.render(tx, contact, lambda page: page)
        )

    def save(self, contact: UUID, profile: Profile) -> None:
        self.sessions.authorized_write(
            self.token, lambda tx: self.views.save_profile(tx, contact, profile)
        )


@pytest.fixture
def world() -> Iterator[World]:
    admin_url = os.environ["DATABASE_URL"]
    suffix, password = uuid4().hex[:12], secrets.token_hex(16)
    name, login = f"relance_people_{suffix}", f"people_web_{suffix}"
    with psycopg.connect(admin_url, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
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
                for statement in GRANTS:
                    targets = re.split(r" (?:TO|FROM) ", statement)[-1]
                    if "relance_web" in targets.split(", ") and "compose_" not in statement:
                        grant = f"{statement.removesuffix(targets)}{login}"
                        connection.execute(grant.encode())
            web = url.set(username=login, password=password).render_as_string(hide_password=False)
            yield World(database, web, FieldProtector(secrets.token_bytes(32)))
        finally:
            admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))
            admin.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(login)))


def test_facts_come_from_direct_chats_and_leave_out_deleted_messages(world: World) -> None:
    dana, robin = str(uuid4()), str(uuid4())
    direct = world.ingest.enable(dana, "direct", "Direct")
    world.ingest.enable("team", "group", "Team")
    silent = world.ingest.enable(robin, "direct", "Silent")
    world.say(dana, 0, "first")
    world.say(dana, 1, "answer", mine=True)
    world.say(dana, 72, "again")
    world.say(dana, 200, "in the group", group="team")
    # Robin writes only in the group, and the owner writes to Robin, who never answers there.
    world.say(robin, 2, "group only", group="team")
    world.say(robin, 30, "are you there", mine=True)
    world.say(dana, 300, "taken back")
    world.ingest.ingest(
        {
            "sourceUuid": dana,
            "dataMessage": {
                "timestamp": START + 301 * HOUR,
                "remoteDelete": {"targetTimestamp": START + 300 * HOUR},
            },
        }
    )
    people = world.people()
    person = people[world.contact(dana)]
    assert person.last_theirs == datetime(2026, 3, 4, 12, tzinfo=UTC)
    assert person.last_mine == datetime(2026, 3, 1, 13, tzinfo=UTC)
    assert person.waiting
    quiet = people[world.contact(robin)]
    assert quiet.last_theirs is None and quiet.last_mine is not None and not quiet.waiting

    page = world.page(person.id)
    assert (page.facts.recent, page.facts.theirs_started, page.facts.mine_started) == (3, 2, 0)
    assert [row["text"] for row in page.messages] == ["first", "answer", "again", None]
    page = world.page(quiet.id)
    assert silent in {row["id"] for row in page.conversations}
    assert [row["text"] for row in page.messages] == ["are you there"]
    assert silent not in {row["id"] for row in page.authored}

    world.ingest.disable(direct)
    assert world.people()[person.id].last_theirs is None
    assert world.page(person.id).messages == []


def test_a_profile_stays_reachable_and_survives_a_merge_and_its_undo(world: World) -> None:
    dana, other, stranger = str(uuid4()), str(uuid4()), str(uuid4())
    scope = world.ingest.enable(dana, "direct", "Direct")
    second = world.ingest.enable(other, "direct", "Second")
    world.say(dana, 0, "hello")
    world.say(other, 1, "hello")
    kept, merged = world.contact(dana), world.contact(other)
    profile = Profile(
        tier=1,
        company="Example Works",
        tags=("mentor",),
        notes="Met at an invented fair",
        cadence_days=7,
        next_on=date(2026, 3, 9),
    )
    world.save(merged, profile)
    assert world.page(merged).profile == profile
    assert world.people()[merged].due == date(2026, 3, 9)

    book = ContactBook(world.admin)
    merge = book.merge(merged, kept)
    people = world.people()
    assert merged not in people and people[kept].profile == profile
    assert world.page(kept).profile == profile
    own = Profile(tier=3, company="Another Example")
    world.save(kept, own)
    page = world.page(kept)
    assert page.profile == own and page.merged == [profile]
    book.undo(merge)
    assert world.page(kept).profile == own
    assert world.page(merged).profile == profile

    # Disabling hides the messages, and the owner's profile remains.
    world.ingest.disable(second)
    assert world.people()[merged].profile == profile
    assert world.page(merged).conversations == []
    world.save(merged, Profile())
    assert merged not in world.people()

    # Nobody the owner cannot see takes a profile.
    world.ingest.disable(scope)
    with pytest.raises(ContactUnavailable):
        world.save(uuid4(), profile)
    third = world.ingest.enable(stranger, "direct", "Third")
    world.say(stranger, 2, "hi")
    unseen = world.contact(stranger)
    world.ingest.disable(third)
    with pytest.raises(ContactUnavailable):
        world.save(unseen, profile)


def test_approved_notes_of_the_person_are_on_the_page(world: World) -> None:
    dana = str(uuid4())
    scope = world.ingest.enable(dana, "direct", "Direct", knowledge=True)
    world.say(dana, 0, "We chose the blue one")
    contact = world.contact(dana)
    with psycopg.connect(world.admin, row_factory=dict_row) as connection:
        source = connection.execute("SELECT id, author_identity_id FROM ingest.messages").fetchone()
        assert source
        candidate = connection.execute(
            "INSERT INTO knowledge.candidates (kind, conversation_id, identity_id, subject, body, "
            "original_subject, original_body, confidence) VALUES ('decision', %s, %s, 'Colour', "
            "'Blue', 'Colour', 'Blue', 0.9) RETURNING id, ref",
            (scope, source["author_identity_id"]),
        ).fetchone()
        assert candidate
        for table in ("candidate_sources", "candidate_dependencies"):
            connection.execute(
                sql.SQL(
                    "INSERT INTO knowledge.{} (candidate_id, message_id, source_version_set) "
                    "VALUES (%s, %s, true)"
                ).format(sql.Identifier(table)),
                (candidate["id"], source["id"]),
            )
        connection.execute(
            "SELECT * FROM knowledge.decide_candidate(%s, %s, 'approve', 1, NULL, NULL)",
            (scope, candidate["ref"]),
        )
    assert [note["body"] for note in world.page(contact).notes] == ["Blue"]
    world.ingest.set_knowledge(scope, False)
    assert world.page(contact).notes == []


def test_a_purge_deletes_the_profile_at_once(world: World) -> None:
    dana = str(uuid4())
    world.ingest.enable(dana, "direct", "Direct")
    world.say(dana, 0, "hello")
    contact = world.contact(dana)
    world.save(contact, Profile(company="Example Works"))
    with psycopg.connect(world.web) as connection:
        assert connection.execute(
            "SELECT core.web_request_purge('contact', %s, seen) "
            "FROM core.web_purge_scope('contact', %s)",
            (contact, contact),
        ).fetchone() == ("accepted",)
    assert world.rows("SELECT * FROM crm.contact_profiles") == []
    assert contact not in world.people()
    with pytest.raises(ContactUnavailable):
        world.save(contact, Profile(company="Example Works"))
    with (
        psycopg.connect(world.web) as connection,
        pytest.raises(psycopg.errors.InsufficientPrivilege),
    ):
        connection.execute("INSERT INTO crm.contact_profiles (contact_id) VALUES (%s)", (contact,))


def test_the_owner_fills_a_profile_and_acts_on_items_from_the_pages(world: World) -> None:
    dana = str(uuid4())
    scope = world.ingest.enable(dana, "direct", "Direct")
    world.say(dana, 0, "Could you send the invented plan?")
    contact = world.contact(dana)
    with psycopg.connect(world.admin) as connection:
        connection.execute(
            "INSERT INTO crm.items (kind, channel, conversation_id, identity_id, summary, "
            "confidence) SELECT 'ask', 'signal', %s, id, 'Send the plan', 0.9 "
            "FROM ingest.identities",
            (scope,),
        )
        connection.execute(
            "INSERT INTO crm.item_sources SELECT item.id, message.id "
            "FROM crm.items item, ingest.messages message"
        )
    client = TestClient(
        create_app(
            IngestStore(world.web, world.protector, OWNER),
            world.sessions,
            None,  # type: ignore[arg-type]
            ["relance.example.test"],
            item_views=ItemViews(world.web),
            items=ItemStore(world.web),
            contacts=world.views,
        ),
        base_url="https://relance.example.test",
        follow_redirects=False,
    )
    client.cookies.set(SESSION, world.token, domain="relance.example.test")
    csrf = world.sessions.csrf(world.token)
    form = dict.fromkeys(FIELDS, "") | {"csrf": csrf, "tier": "2", "company": "Example Works"}
    form |= {"notes": "first\r\nsecond", "tags": "mentor", "next_on": "2026-03-10"}
    assert client.post(f"/contacts/{contact}/profile", data=form).status_code == 303

    listed = client.get("/contacts?q=works&show=waiting&tier=2&sort=due").text
    assert "Example Works" in listed and "Open items: 1" in listed and "Overdue since" in listed
    assert "No one to show" in client.get("/contacts?tier=1").text
    assert "Example Works" in client.get("/contacts/reach-out").text
    page = client.get(f"/contacts/{contact}").text
    assert "first\nsecond</textarea>" in page and "Could you send the invented plan?" in page
    fields = dict(re.findall(r'name="(version|evidence)" value="([^"]+)"', page))
    (action,) = re.findall(r'action="(/items/[^"]+)"', page)
    done = {"csrf": csrf, "action": "done", **fields}
    assert client.post(action, data=done).status_code == 303
    assert world.rows("SELECT status FROM crm.items") == [("done",)]


def test_someone_written_to_who_never_answers_is_a_person(world: World) -> None:
    quiet = str(uuid4())
    world.ingest.enable(quiet, "direct", "New chat")
    world.say(quiet, 0, "nice to meet you", mine=True)
    contact = world.contact(quiet)
    person = world.people()[contact]
    assert person.name == "Signal contact" and person.last_mine is not None
    assert person.last_theirs is None
    world.say(quiet, 5, "likewise")
    assert world.people()[contact].name == f"Example {quiet[:4]}"


def test_a_message_dated_far_ahead_does_not_break_the_list(world: World) -> None:
    far = str(uuid4())
    world.ingest.enable(far, "direct", "Far")
    world.say(far, 0, "hello")
    world.save(world.contact(far), Profile(cadence_days=30))
    world.rows("UPDATE ingest.messages SET sent_at = '9999-12-30T00:00:00Z' RETURNING id")
    assert world.people()[world.contact(far)].due is not None


def test_an_unanswered_person_takes_the_name_of_their_chat(world: World) -> None:
    named = str(uuid4())
    world.ingest.enable(named, "direct", "Jane Example")
    world.say(named, 0, "nice to meet you", mine=True)
    assert world.people()[world.contact(named)].name == "Jane Example"


def test_a_name_that_is_not_valid_text_does_not_stop_ingest(world: World) -> None:
    odd = str(uuid4())
    world.ingest.enable(odd, "direct", "Odd")
    message = {"timestamp": START, "message": "hello"}
    envelope = {"sourceUuid": odd, "sourceName": "Bad \ud800 name", "dataMessage": message}
    assert world.ingest.ingest(envelope)
