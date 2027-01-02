"""Who is waiting or due, and how the two lists read on a phone. No database."""

from dataclasses import fields
from datetime import UTC, date, datetime, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest

from relance.crm.people import Person, Profile, due_on, reach_out, waiting_on_me
from relance.relay.commands import parse
from relance.relay.follow_ups import FollowUps, page_origin, render
from relance.relay.highlights import Composer, Rules
from relance.relay.service import MAX_MESSAGE, TAG
from relance.relay.store import Item, Snapshot

NOW = datetime(2026, 3, 20, 7, 30, tzinfo=UTC)
TODAY = date(2026, 3, 20)
ORIGIN = "https://relance.example"
ROOM = MAX_MESSAGE - len(TAG)


def person(name: str, tier: int | None = None, hours: float = 48, **more: object) -> Person:
    values: dict[str, object] = {"last_theirs": NOW - timedelta(hours=hours)}
    return Person(uuid4(), name, profile=Profile(tier=tier), **{**values, **more})  # type: ignore[arg-type]


def listed(waiting: list[Person], due: list[Person] | None = None) -> FollowUps:
    due = due or []
    numbers = {p.id: n for n, p in enumerate((*waiting[:5], *due[:5]), 1)}
    return FollowUps(NOW, tuple(waiting), tuple(due), numbers)


@pytest.mark.parametrize("tier,days", [(1, 30), (2, 90), (3, 180)])
def test_a_tier_alone_sets_the_cadence_and_a_number_of_days_replaces_it(
    tier: int, days: int
) -> None:
    last = NOW - timedelta(days=400)
    assert due_on(Profile(tier=tier), last, None, TODAY) == (last + timedelta(days=days)).date()
    assert (
        due_on(Profile(tier=tier, cadence_days=7), last, None, TODAY)
        == (last + timedelta(days=7)).date()
    )
    assert due_on(Profile(tier=tier), None, None, TODAY) == TODAY
    assert due_on(Profile(), last, None, TODAY) is None


def test_waiting_is_old_enough_and_unanswered_by_tier_then_newest() -> None:
    people = [
        person("Untiered", hours=900),
        person("Newer key", 1, hours=30),
        person("Older key", 1, hours=60),
        person("Too new", 1, hours=19),
        person("Settled", 1, settled=True),
        person("Answered", 1, last_mine=NOW - timedelta(hours=1)),
        person("Casual", 3),
    ]
    found = waiting_on_me(people, NOW)
    assert [p.name for p in found] == ["Newer key", "Older key", "Casual", "Untiered"]


def test_each_line_has_a_number_a_name_an_age_and_a_link() -> None:
    due = person("Robin Sample", 2, due=TODAY - timedelta(days=2))
    today = person("Sam Sample", due=TODAY)
    text = render(listed([person("Dana Example", 1)], reach_out([due, today], TODAY)), ORIGIN, ROOM)
    assert text == (
        "Waiting on you (skip N: no reply needed; talked N: we talked):\n"
        "1. Dana Example (Key), 2 days waiting\n"
        f"{ORIGIN}/p/1\n"
        "Reach out (skip N: later; key N, important N, casual N set the tier):\n"
        "2. Robin Sample (Important), 2 days overdue\n"
        f"{ORIGIN}/p/2\n"
        "3. Sam Sample, due today\n"
        f"{ORIGIN}/p/3"
    )
    assert render(listed([]), ORIGIN, ROOM) == ""


def test_lists_are_capped_and_always_fit() -> None:
    many = [person("Long Fictive Name " * 5) for _ in range(9)]
    text = render(listed(many, many), ORIGIN, ROOM)
    assert text.count("/p/") == 10 and f"and 4 more: {ORIGIN}/contacts/reach-out" in text
    longest = "https://" + "a" * 112
    assert 0 < len(render(listed(many, many), longest, ROOM)) <= ROOM
    assert len(render(listed(many, many), longest, 400)) <= 400


@pytest.mark.parametrize("origin", ["http://localhost:8000", "http://127.0.0.1:8000"])
def test_an_address_only_this_computer_opens_is_left_out(origin: str) -> None:
    assert page_origin(origin) is None
    assert "http" not in render(listed([person("Dana Example")]), origin, ROOM)


def test_a_name_cannot_add_a_link_or_a_line() -> None:
    text = render(listed([person("evil.example\n9. www.evil.example")]), ORIGIN, ROOM)
    assert "evil" not in text and "\n9." not in text and "[link]" in text


def test_the_digest_lists_people_before_items_and_fits() -> None:
    composer = Composer(Rules(ZoneInfo("UTC")), ORIGIN, ROOM)
    old = NOW - timedelta(days=1)
    items = tuple(
        Item(n, "ask", "signal", "Dana Example", "word " * 40, None, False, old, old)
        for n in range(1, 9)
    )
    many = [person("Long Fictive Name " * 5) for _ in range(9)]
    draft = composer.compose("digest", NOW, Snapshot(items), listed(many, many))
    assert draft is not None and len(draft.text) <= ROOM
    assert draft.text.index("Waiting on you") < draft.text.index("Open items:")
    assert draft.refs and "more: " in draft.text
    alone = composer.compose("digest", NOW, Snapshot(), listed(many[:1]))
    assert alone is not None and alone.text.startswith("Digest: 0 open, 0 due today\nWaiting")
    assert composer.compose("digest", NOW, Snapshot(), listed([])) is None


def test_the_lists_hold_names_tiers_and_dates_only() -> None:
    assert {field.name for field in fields(FollowUps)} == {
        "now",
        "waiting",
        "due",
        "numbers",
        "reconnect",
    }


@pytest.mark.parametrize("text", ["skip", "key", "skip two", "key 0", "people 2", "casual 1 2"])
def test_the_new_commands_need_exactly_what_they_say(text: str) -> None:
    for quoted in (False, True):
        assert parse(text, now=NOW, zone=ZoneInfo("UTC"), quoted=quoted) is None


def test_a_backlog_is_counted_and_hides_no_new_wait() -> None:
    old = [person(f"Old {n}", hours=24 * 40) for n in range(7)]
    fresh = person("Fresh Fictive")
    kept = person("Old Key", 1, hours=24 * 90)
    waiting = waiting_on_me([*old, fresh, kept], NOW)
    text = render(FollowUps(NOW, tuple(waiting), (), {fresh.id: 1, kept.id: 2}), ORIGIN, ROOM)
    assert "2. Old Key (Key), 90 days waiting" in text and "1. Fresh Fictive" in text
    assert f"and 7 older: {ORIGIN}/contacts?show=waiting&sort=reply" in text and "Old 0" not in text
    assert "more" not in text
    alone = render(FollowUps(NOW, tuple(old), ()), ORIGIN, ROOM)
    assert alone.endswith(f"and 7 older: {ORIGIN}/contacts?show=waiting&sort=reply")


def test_writing_again_does_not_restart_the_wait() -> None:
    again = person("Dana Example", hours=1, since=NOW - timedelta(days=4))
    assert waiting_on_me([again], NOW) == [again]
    assert "4 days waiting" in render(listed([again]), ORIGIN, ROOM)


def test_nothing_is_due_before_the_day_it_was_put_off_to() -> None:
    last = NOW - timedelta(days=100)
    later = TODAY + timedelta(days=30)
    assert due_on(Profile(tier=1), last, None, TODAY, later) == later
    assert due_on(Profile(tier=1), NOW, None, TODAY, TODAY) == TODAY + timedelta(days=30)
    assert due_on(Profile(), last, None, TODAY, later) is None


def test_later_is_another_word_for_skip() -> None:
    zone = ZoneInfo("UTC")
    assert parse("Later 2", now=NOW, zone=zone) == parse("skip 2", now=NOW, zone=zone)
    assert parse("later", now=NOW, zone=zone, quoted=True) is None
