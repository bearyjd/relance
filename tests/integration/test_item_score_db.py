"""Today by score and the digest by age, over the same items, as DESIGN.md orders them."""

import re
import secrets
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import psycopg
import pytest
from psycopg.conninfo import make_conninfo
from test_highlights_db import World, at, world
from test_proposal_writes_db import Chat, answer, database_url, entry, migrated

from relance.deploy import GRANTS
from relance.relay.service import ZONE as RELAY_ZONE
from relance.web.item_views import LIMIT, ZONE, ItemViews

__all__ = ["database_url", "migrated", "world"]
WEB_ROLE = "relance_score_fixture"


@pytest.fixture
def web(world: World) -> Iterator[str]:
    """The same database with only the rights the web service has."""
    password = secrets.token_hex(16)
    with psycopg.connect(world.admin) as admin:
        admin.execute(f"CREATE ROLE {WEB_ROLE} LOGIN PASSWORD '{password}'".encode())
        for grant in GRANTS:
            if "relance_web" in grant:
                fixture = grant.replace("relance_ingest, relance_web", WEB_ROLE)
                admin.execute(fixture.replace("relance_web", WEB_ROLE).encode())
    try:
        yield make_conninfo(world.admin, user=WEB_ROLE, password=password)
    finally:
        with psycopg.connect(world.admin) as admin:
            admin.execute(f"DROP OWNED BY {WEB_ROLE}".encode())
            admin.execute(f"DROP ROLE {WEB_ROLE}".encode())


def today(url: str, now: datetime) -> list[str]:
    return [row["summary"] for row in ItemViews(url, clock=lambda: now).list_rows("today")]


def digest(world: World, now: datetime) -> list[str]:
    """The items of the digest that the scheduler sends at this time, as the relay role."""
    before = len(world.sent)
    world.tick(now)
    [text] = [text for _, text in world.sent[before:] if "Digest:" in text]
    return re.findall(r"^\d+\. Dana Example: (\w+)", text, re.MULTILINE)


def test_today_follows_the_score_as_the_time_and_a_vip_change(world: World, web: str) -> None:
    assert ZONE == RELAY_ZONE  # Both must mean the same day by "due today".
    world.item(at(8, day=-10), "Oldest")
    world.item(at(8, day=-2), "Dated", due_at=at(0, day=2))
    friend = world.item(at(8, day=-1), "Friend")
    # Only the friend's item is from the contact who becomes a VIP.
    world.execute("UPDATE crm.items SET identity_id = NULL WHERE ref <> %s", friend)

    # Due within 3 days: 20 + 2.9. Ten days old: 14.3. One day old: 1.4. Each has 9 on top.
    assert today(web, at(8)) == ["Dated", "Oldest", "Friend"]
    stored = world.execute("SELECT xmin::text, * FROM crm.items ORDER BY ref")

    assert world.execute("SELECT crm.web_set_vip(%s, true)", world.contact) == [(True,)]
    assert today(web, at(8)) == ["Friend", "Dated", "Oldest"]
    assert world.execute("SELECT crm.web_set_vip(%s, false)", world.contact) == [(True,)]
    assert today(web, at(8)) == ["Dated", "Oldest", "Friend"]
    world.execute("SELECT crm.web_set_vip(%s, true)", world.contact)

    # Due today is worth more than a VIP, from midnight in the owner's time zone.
    assert today(web, at(23, 59, day=1)) == ["Friend", "Dated", "Oldest"]
    assert today(web, at(0, day=2)) == ["Dated", "Friend", "Oldest"]
    # Nothing but the clock moved it: no item was written.
    assert world.execute("SELECT xmin::text, * FROM crm.items ORDER BY ref") == stored


def test_the_digest_stays_oldest_first_with_what_is_due_today_on_top(world: World) -> None:
    world.item(at(8, day=-10), "Oldest")
    world.item(at(8, day=-2), "Dated", due_at=at(0, day=2))
    world.item(at(8, day=-1), "Newest")
    assert digest(world, at(8)) == ["Oldest", "Dated", "Newest"]
    world.vip()
    assert digest(world, at(8, day=1)) == ["Oldest", "Dated", "Newest"]
    assert digest(world, at(8, day=2)) == ["Dated", "Oldest", "Newest"]


def test_the_most_urgent_item_is_not_cut_off_by_older_ones(world: World, web: str) -> None:
    world.execute(
        "INSERT INTO crm.items (kind, channel, conversation_id, summary, confidence, created_at) "
        "SELECT 'ask', 'signal', %s, 'Old', 0.9, %s FROM generate_series(1, %s)",
        world.conversation,
        at(0, day=-20),
        LIMIT,
    )
    world.item(at(7), "Overdue", due_at=at(0, day=-1))
    shown = today(web, at(8))
    assert len(shown) == LIMIT and shown[:2] == ["Overdue", "Old"]
    waiting = ItemViews(web, clock=lambda: at(8)).list_rows("waiting-on-me")
    assert len(waiting) == LIMIT and {row["summary"] for row in waiting} == {"Old"}


def test_an_edited_message_moves_its_item(database_url: str) -> None:
    chat = Chat(database_url)
    chat.them("Please send the survey")
    second = chat.them("Please book the pretend room")
    chat.write(
        answer(
            [
                entry("ask", "p1", "Send the survey", "m1"),
                entry("ask", "p1", "Book the room", "m2"),
            ]
        )
    )
    now = datetime.now(UTC)
    assert today(database_url, now) == ["Send the survey", "Book the room"]
    [ref] = [row["ref"] for row in chat.items() if row["summary"] == "Book the room"]
    chat.edit(second, "Please book the pretend room by tomorrow")
    due = (now + timedelta(days=1)).date().isoformat()
    chat.write(answer([entry("ask", "p1", "Book the room soon", "m2", same_as=ref, due_date=due)]))
    assert today(database_url, now) == ["Book the room soon", "Send the survey"]
