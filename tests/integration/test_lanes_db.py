"""The home lanes, "we talked", later, circles and the weekly reconnect on PostgreSQL."""

import re
import secrets
import time
from datetime import timedelta
from uuid import UUID, uuid4

import psycopg
import pytest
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
        """Press a button, with what the person's page holds now unless told otherwise."""
        if action in ("talked", "later") and "seen" not in data:
            data["seen"] = self.seen(contact)
        response = self.client.post(
            f"/contacts/{contact}/{action}",
            data={"csrf": self.sessions.csrf(self.token), **data},
        )
        return response.status_code

    def seen(self, contact: UUID) -> str:
        found = self.client.get(f"/contacts/{contact}")
        match = re.search(r'name="seen" value="([^"]*)"', found.text)
        return match[1] if match else ""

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


def history(
    world: World,  # noqa: F811
    who: str,
    name: str,
    *,
    turns: int = 12,
    mine: tuple[int, ...] = (1, 3, 5, 7, 9, 11),
) -> None:
    for turn in range(turns):
        world.say(who, QUIET + turn, mine=turn in mine, name=name)


def test_one_lapsed_person_a_week_stays_until_dismissed(world: World) -> None:  # noqa: F811
    dana, robin, sam = (world.person(n) for n in "abc")
    history(world, dana, "Dana Example")
    history(world, robin, "Robin Sample")
    history(world, sam, "Sam Brief", turns=9, mine=(1, 3, 5, 8))  # Too little history.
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
    assert world.run(Verb.SKIP, number) == "Left out of reconnect: Robin Sample."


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


@pytest.mark.parametrize("button", ["talked", "later"])
def test_a_button_on_a_stale_page_covers_only_what_it_showed(world: World, button: str) -> None:  # noqa: F811
    dana = world.person("a")
    world.say(dana, 200, name="Dana Example")
    contact = world.contact(dana)
    site = Site(world)
    stale = site.seen(contact)
    world.say(dana, 300, name="Dana Example")  # Arrives while the page is open.
    assert site.post(contact, button, seen=stale) == 303
    # Talking answered the older message, so the wait starts again. Later answered nothing.
    lane = site.lane("This week" if button == "talked" else "Overdue")
    assert "Dana Example" in lane and "Your reply" in lane
    assert "Dana Example" in world.run(Verb.PEOPLE)
    assert "Waiting on your reply" in site.get(f"/contacts/{contact}")
    for wrong in ("yesterday", "2026-03-01T00:00:00"):
        assert site.post(contact, button, seen=wrong) == 422
    assert site.post(contact, button) == 303
    assert "No one" in world.run(Verb.PEOPLE)


def test_a_button_on_a_page_that_showed_no_message_covers_none(world: World) -> None:  # noqa: F811
    dana = world.person("a")
    world.say(dana, 0, mine=True)
    world.say(dana, 1, mine=True)
    site = Site(world)
    world.say(dana, 2, name="Dana Example")
    contact = world.contact(dana)
    assert site.post(contact, "talked", seen="") == 303
    assert "waiting" in world.run(Verb.PEOPLE)


def test_someone_put_off_or_vip_is_never_only_counted(world: World) -> None:  # noqa: F811
    dana, robin, sam = (world.person(n) for n in "abc")
    for who, name in ((dana, "Dana Example"), (robin, "Robin Sample"), (sam, "Sam Plain")):
        world.say(who, -24 * 60, name=name)
    world.rows(
        "INSERT INTO crm.contact_prefs (contact_id, vip) VALUES (%s, true) RETURNING vip",
        world.contact(robin),
    )
    site = Site(world)
    assert "Robin Sample" in site.lane("Overdue") and "Dana Example" not in site.get()
    listed = world.run(Verb.PEOPLE)
    assert "Robin Sample" in listed and "Dana" not in listed and "and 2 older" in listed

    assert site.post(world.contact(dana), "later") == 303
    assert "Dana Example" in site.lane("Later")
    site.now = NOW + timedelta(days=8)
    assert "Dana Example" in site.lane("Overdue")
    with psycopg.connect(world.relay) as connection:
        found = render(read(connection, site.now), ORIGIN, 1700)
    assert "Dana Example" in found and "Sam Plain" not in found


def test_the_pick_never_hides_or_answers_someone_waiting(world: World) -> None:  # noqa: F811
    dana = world.person("a")
    history(world, dana, "Dana Example", mine=(0, 2, 4, 6))  # Their last word is unanswered.
    site = Site(world)
    assert "Reconnect this week" not in site.get()

    robin = world.person("b")
    history(world, robin, "Robin Sample")
    assert "Robin Sample" in site.get().split("<h2>Overdue")[0]
    number = world.number("Robin")
    world.say(robin, 400, name="Robin Sample")  # They write after being picked.
    assert "Robin Sample" in site.lane("This week")
    reply = world.run(Verb.SKIP, number)
    assert reply == (
        "Left out of reconnect: Robin Sample. "
        f"They have written; if no reply is needed, send skip {number} again."
    )
    assert "Robin Sample" in world.run(Verb.PEOPLE)
    assert world.run(Verb.SKIP, number).startswith("No reply needed")


def test_the_pick_needs_three_messages_of_the_owners(world: World) -> None:  # noqa: F811
    dana = world.person("a")
    history(world, dana, "Dana Example", mine=(10, 11))
    site = Site(world)
    assert "Reconnect this week" not in site.get()
    world.say(dana, QUIET + 20, mine=True)
    assert "Reconnect this week" in site.get()


def test_later_on_the_reconnect_person_removes_the_card(world: World) -> None:  # noqa: F811
    dana = world.person("a")
    history(world, dana, "Dana Example")
    site = Site(world)
    assert "Reconnect this week" in site.get()
    assert site.post(world.contact(dana), "later") == 303
    assert "Reconnect this week" not in site.get()


def test_the_overflow_link_lists_replies_owed_first(world: World) -> None:  # noqa: F811
    site = Site(world)
    for n in range(36):
        who = world.person(f"due{n}")
        world.say(who, -24 * 100, name=f"Aaron {n:02}")
        world.say(who, -24 * 99, mine=True)
        world.rows(
            "INSERT INTO crm.contact_profiles (contact_id, tier) VALUES (%s, 1) RETURNING tier",
            world.contact(who),
        )
    zoe = world.person("z")
    world.say(zoe, 0, name="Zoe Example")
    assert 'href="/contacts?sort=reply"' in site.get()
    page = site.get("/contacts?sort=reply")
    assert page.index("Zoe Example") < page.index("Aaron 00")


def test_the_web_role_reads_one_number_through_a_function_only(world: World) -> None:  # noqa: F811
    with (
        psycopg.connect(world.web) as connection,
        pytest.raises(psycopg.errors.InsufficientPrivilege),
    ):
        connection.execute("SELECT number_enc FROM ingest.signal_numbers")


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
              FROM many, generate_series(1, 274) i;
            INSERT INTO crm.contact_profiles (contact_id, tier, circle)
            SELECT contact, 1 + n % 3, (ARRAY['', 'work', 'personal', 'network'])[1 + n % 4]
              FROM many WHERE n % 2 = 0;
            INSERT INTO crm.answered (identity_id, snoozed_upto, snoozed_until)
            SELECT identity, timestamptz '2025-01-02', '2026-03-25' FROM many WHERE n % 4 = 1;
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


def waits(world: World, site: Site, name: str) -> bool:  # noqa: F811
    """On the phone and on the home page alike."""
    listed = name in world.run(Verb.PEOPLE)
    page = site.get()
    lane = site.lane("Overdue") + site.lane("This week")
    assert listed == (name in lane and "Your reply" in lane), page
    return listed


@pytest.mark.parametrize("answer", ["talked", "later", "skip", "talked from the phone"])
def test_a_merge_never_lets_one_records_answer_cover_the_other(world: World, answer: str) -> None:  # noqa: F811
    dana, other = world.person("a"), world.person("b")
    world.say(other, 200, name="Dana Other")  # Older, and never answered.
    world.say(dana, 300, name="Dana Example")
    kept, merged = world.contact(dana), world.contact(other)
    site = Site(world)
    number = world.number("Dana Example")
    if answer == "skip":
        world.run(Verb.SKIP, number)
    elif answer == "talked from the phone":
        world.run(Verb.TALKED, number)
    else:
        assert site.post(kept, answer) == 303
    merge = ContactBook(world.admin).merge(merged, kept)
    assert waits(world, site, "Dana Example")
    ContactBook(world.admin).undo(merge)
    assert waits(world, site, "Dana Other") and not waits(world, site, "Dana Example")


def test_an_answer_after_a_merge_covers_both_and_the_undo_keeps_it(world: World) -> None:  # noqa: F811
    dana, other = world.person("a"), world.person("b")
    world.say(other, 200, name="Dana Other")
    world.say(dana, 300, name="Dana Example")
    kept = world.contact(dana)
    site = Site(world)
    merge = ContactBook(world.admin).merge(world.contact(other), kept)
    assert site.post(kept, "talked") == 303
    assert not waits(world, site, "Dana")
    ContactBook(world.admin).undo(merge)
    assert not waits(world, site, "Dana")


def test_a_clock_running_ahead_hides_nothing_and_can_be_skipped(world: World) -> None:  # noqa: F811
    dana = world.person("a")
    world.say(dana, 0, name="Dana Example")
    world.say(dana, 24 * 3000, name="Dana Example")  # Years ahead.
    # It counts from when it was stored, which the test moves to before the clock it uses.
    world.rows(
        "UPDATE ingest.messages SET stored_at = %s WHERE sent_at > %s RETURNING id",
        NOW - timedelta(days=2),
        NOW,
    )
    site = Site(world)
    contact = world.contact(dana)
    number = world.number("Dana")
    assert world.run(Verb.SKIP, number).startswith("No reply needed")
    assert not waits(world, site, "Dana Example")
    world.say(dana, 430, name="Dana Example")  # An honest one, after the future one arrived.
    assert waits(world, site, "Dana Example")
    for button in ("talked", "later"):
        assert site.post(contact, button) == 303
        assert "No one" in world.run(Verb.PEOPLE)
        world.say(dana, 431 if button == "talked" else 432, name="Dana Example")
        assert "Dana Example" in world.run(Verb.PEOPLE)


def test_the_number_is_the_one_of_the_enabled_chat_latest_observed(world: World) -> None:  # noqa: F811
    dana, other, third = (world.person(n) for n in "abc")
    for hour, who in enumerate((dana, other, third)):
        world.say(who, hour, name="Dana Example")
    contact = world.contact(dana)
    for who, number, observed in (
        (dana, "+12025550101", 1),
        (other, "+12025550102", 2),
        (third, "+12025550103", 3),
    ):
        [(identity,)] = world.rows("SELECT id FROM ingest.identities WHERE value = %s", who)
        world.rows(
            "INSERT INTO ingest.signal_numbers "
            "(identity_id, number_enc, key_version, observed_at_ms) "
            "VALUES (%s, %s, %s, %s) RETURNING identity_id",
            identity,
            world.protector.protect("signal_number", identity, number),
            world.protector.key_version,
            observed,
        )
    for who in (other, third):
        ContactBook(world.admin).merge(world.contact(who), contact)
    site = Site(world)
    assert "+12025550103" in site.get(f"/contacts/{contact}")
    world.rows(
        "UPDATE ingest.conversations SET enabled = false WHERE external_id = %s RETURNING id", third
    )
    assert "+12025550102" in site.get(f"/contacts/{contact}")
