"""The home lanes, "we talked", later, circles and the weekly reconnect on PostgreSQL."""

import re
import secrets
import time
from datetime import timedelta
from uuid import UUID, uuid4

import psycopg
from argon2 import PasswordHasher
from fastapi.testclient import TestClient
from psycopg.rows import dict_row
from test_follow_ups_db import (
    NOW,
    ORIGIN,
    OWNER,
    World,
    world,  # noqa: F401 - the fixture
)

from relance.crm.people import Profile
from relance.db.limits import LIMITS
from relance.ingest.identity import ContactBook
from relance.ingest.store import IngestStore
from relance.relay.commands import Verb
from relance.relay.follow_ups import read, render
from relance.web.auth import Sessions
from relance.web.browser import SESSION, create_app
from relance.web.contacts import Contacts

HOST = "relance.example.test"
QUIET = -24 * 200  # Hours from the start: long before now.


class Site:
    def __init__(self, given: World) -> None:
        self.sessions = Sessions(given.web, PasswordHasher().hash(secrets.token_urlsafe(32)))
        self.token = self.sessions.create()
        self.now = NOW
        store = IngestStore(given.web, given.protector, OWNER)
        self.views = Contacts(store, clock=lambda: self.now)
        self.client = TestClient(
            create_app(
                store,
                self.sessions,
                None,  # type: ignore[arg-type]
                [HOST],
                contacts=self.views,
            ),
            base_url=f"https://{HOST}",
            follow_redirects=False,
        )
        self.client.cookies.set(SESSION, self.token, domain=HOST)

    def get(self, path: str = "/") -> str:
        response = self.client.get(path)
        assert response.status_code == 200, response.text
        return response.text

    def post(self, contact: UUID, action: str, **data: str) -> int:
        response = self.client.post(
            f"/contacts/{contact}/{action}",
            data={"csrf": self.sessions.csrf(self.token), **data},
        )
        return response.status_code

    def lane(self, heading: str) -> str:
        page = self.get()
        return page.split(f"<h2>{heading} ")[1].split("</section>")[0]


def test_we_talked_and_later_on_the_page_and_the_phone(world: World) -> None:  # noqa: F811
    dana = world.person("a")
    world.say(dana, 200, name="Dana Example")
    contact = world.contact(dana)
    site = Site(world)
    assert "Dana Example" in site.lane("Overdue") and "Your reply" in site.lane("Overdue")

    assert site.post(contact, "later") == 303
    assert "Dana Example" in site.lane("Later") and "back 27 Mar" in site.lane("Later")
    assert world.run(Verb.PEOPLE) == "No one is waiting on you, and no one is due."
    world.say(dana, 300, name="Dana Example")  # A newer message brings them back.
    assert "Dana Example" not in site.lane("Later")
    assert "Dana Example" in world.run(Verb.PEOPLE)

    assert site.post(contact, "talked") == 303
    assert "Dana Example" not in site.get() and "No one" in world.run(Verb.PEOPLE)
    page = site.get(f"/contacts/{contact}")
    assert "You talked 20 Mar 2026" in page and "Waiting on your reply" not in page

    # A tier: the talk is the last contact, so they are due a cadence after it.
    site.sessions.authorized_write(
        site.token, lambda tx: site.views.save_profile(tx, contact, Profile(tier=1))
    )
    assert "due 19 Apr" in site.lane("Later")
    assert site.post(uuid4(), "talked") == 404


def test_talked_from_the_phone_keeps_a_later_message_waiting(world: World) -> None:  # noqa: F811
    dana = world.person("a")
    world.say(dana, 0, name="Dana Example")
    number = world.number("Dana")
    before = NOW - timedelta(days=1)
    world.say(dana, 434, name="Dana Example")  # After the command below was written.
    assert world.run(Verb.TALKED, number, before) == "Noted: you talked with Dana Example."
    assert "Dana Example" in world.run(Verb.PEOPLE)
    assert "you talked with Dana" in world.run(Verb.TALKED, number)
    assert "No one" in world.run(Verb.PEOPLE)
    assert "no person 999" in world.run(Verb.TALKED, 999)
    assert world.rows("SELECT 1 FROM core.audit_log WHERE action = 'command.talked'")


def test_circle_and_help_are_kept_through_a_merge_and_its_undo(world: World) -> None:  # noqa: F811
    dana, other = world.person("a"), world.person("b")
    world.say(dana, 0, name="Dana Example")
    world.say(other, 1, name="Dana Other")
    kept, merged = world.contact(dana), world.contact(other)
    site = Site(world)
    assert site.post(merged, "circle", circle="work") == 303
    assert site.post(merged, "circle", circle="enemies") == 422
    site.sessions.authorized_write(
        site.token,
        lambda tx: site.views.save_profile(
            tx, merged, Profile(tier=2, they_help="intros", i_help="hiring")
        ),
    )
    merge = ContactBook(world.admin).merge(merged, kept)
    page = site.get(f"/contacts/{kept}")
    assert "intros" in page and "hiring" in page and 'aria-pressed="true">Work' in page

    # A tier from the phone makes the record its own profile, without losing the rest.
    world.run(Verb.KEY, world.number("Dana"))
    query = "SELECT tier, circle, they_help, i_help FROM crm.contact_profiles WHERE contact_id = %s"
    assert world.rows(query, kept) == [(1, "work", "intros", "hiring")]
    assert site.post(kept, "circle", circle="personal") == 303
    ContactBook(world.admin).undo(merge)
    assert world.rows(query, merged) == [(2, "work", "intros", "hiring")]
    assert world.rows(query, kept) == [(1, "personal", "intros", "hiring")]


def history(world: World, who: str, name: str, start: float = QUIET) -> None:  # noqa: F811
    for turn in range(12):
        world.say(who, start + turn, mine=turn % 2 == 1, name=name)


def test_one_lapsed_person_a_week_stays_until_dismissed(world: World) -> None:  # noqa: F811
    dana, robin, sam = (world.person(n) for n in "abc")
    history(world, dana, "Dana Example")
    history(world, robin, "Robin Sample")
    world.say(sam, QUIET, name="Sam Brief")  # Too little history.
    world.say(sam, QUIET + 1, mine=True)
    site = Site(world)

    def picked() -> str | None:
        page = site.get()
        if "Reconnect this week" not in page:
            return None
        found = re.search(r'<bdi class="name">([^<]+)</bdi>', page)
        assert found
        return found[1]

    first = picked()
    assert first in {"Dana Example", "Robin Sample"} and picked() == first
    site.now = NOW + timedelta(days=2)
    assert picked() == first
    listed = world.run(Verb.PEOPLE)
    assert "Reconnect this week" in listed and first in listed and "Sam Brief" not in listed
    [(contact,)] = world.rows("SELECT contact_id FROM crm.reconnects")
    assert site.post(contact, "dismiss-reconnect") == 303
    assert picked() is None and "Reconnect" not in world.run(Verb.PEOPLE)

    site.now = NOW + timedelta(days=7)
    second = picked()
    assert second and second != first
    site.now = NOW + timedelta(days=14)
    assert picked() is None  # Both were picked within half a year.


def test_reconnect_is_in_mondays_digest_and_skip_dismisses_it(world: World) -> None:  # noqa: F811
    dana = world.person("a")
    history(world, dana, "Dana Example")
    with psycopg.connect(world.relay) as connection:
        assert read(connection, NOW, mondays_only=True).reconnect is None  # A Friday.
        monday = read(connection, NOW - timedelta(days=4), mondays_only=True)
    assert "Reconnect this week" in render(monday, ORIGIN, 1700)
    number = world.number("Dana")
    assert "you talked" in world.run(Verb.TALKED, number)
    assert "Reconnect" not in world.run(Verb.PEOPLE)  # No longer quiet.

    robin = world.person("b")
    history(world, robin, "Robin Sample")
    world.rows("DELETE FROM crm.reconnects RETURNING week")
    number = world.number("Robin")
    assert world.run(Verb.SKIP, number) == "Left out this week: Robin Sample."


def test_the_signal_link_needs_their_number(world: World) -> None:  # noqa: F811
    dana = world.person("a")
    world.say(dana, 0, name="Dana Example")
    contact = world.contact(dana)
    site = Site(world)
    assert "Open in Signal" not in site.get(f"/contacts/{contact}")
    [(identity,)] = world.rows("SELECT id FROM ingest.identities WHERE value = %s", dana)
    world.rows(
        "INSERT INTO ingest.signal_numbers (identity_id, number_enc, key_version, observed_at_ms) "
        "VALUES (%s, %s, %s, 1) RETURNING identity_id",
        identity,
        world.protector.protect("signal_number", identity, "+12025550101"),
        world.protector.key_version,
    )
    assert 'href="https://signal.me/#p/+12025550101"' in site.get(f"/contacts/{contact}")


def test_home_is_read_well_within_the_statement_timeout(world: World) -> None:  # noqa: F811
    """300,000 direct messages and 1,100 contacts, as the web role."""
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
            INSERT INTO crm.contact_profiles (contact_id, tier, circle)
            SELECT contact, 1 + n % 3, (ARRAY['', 'work', 'personal', 'network'])[1 + n % 4]
              FROM many WHERE n % 2 = 0;
        """)
    with psycopg.connect(world.admin, autocommit=True) as connection:
        connection.execute("ANALYZE")
    site = Site(world)
    began = time.monotonic()
    with psycopg.connect(world.web, row_factory=dict_row, **LIMITS) as connection:
        assert site.views.reconnect(connection) is not None  # The one costly pick.
    picking = time.monotonic() - began
    began = time.monotonic()
    page = site.get()
    loading = time.monotonic() - began
    with psycopg.connect(world.relay, **LIMITS) as connection:
        read(connection, NOW)
    print(f"pick {picking:.2f}s, home {loading:.2f}s, {len(page) // 1024} kB")
    assert "Reconnect this week" in page and picking < 5 and loading < 5
