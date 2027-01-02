"""Who lands in which lane of the home screen, and in what order. No database."""

from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import uuid4

from relance.crm.lanes import Card, context, initials, lanes
from relance.crm.people import Person, Profile, parse_profile, week_of

NOW = datetime(2026, 3, 20, 12, tzinfo=UTC)
TODAY = date(2026, 3, 20)


def person(name: str, *, circle: str = "", tier: int | None = None, **more: Any) -> Person:
    return Person(uuid4(), name, profile=Profile(tier=tier, circle=circle), **more)


def wrote(days: float) -> dict[str, Any]:
    return {"last_theirs": NOW - timedelta(days=days)}


def due(days: int) -> dict[str, Any]:
    return {"due": TODAY + timedelta(days=days)}


def names(cards: list[Card]) -> list[str]:
    return [card.person.name for card in cards]


def test_each_person_is_in_one_lane_and_a_reply_is_told_apart() -> None:
    found = lanes(
        [
            person("Late reply", **wrote(21)),
            person("New reply", **wrote(2), **due(-50)),  # Waiting comes before due.
            person("Just wrote", **wrote(0.1)),
            person("Old reply", **wrote(90)),
            person("Old but known", circle="work", **wrote(90)),
            person("Put off", snoozed=date(2026, 3, 25), **wrote(9)),
            person("Ignored", ignored=True, **wrote(9)),
            person("Weeks late", **due(-21)),
            person("Today", **due(0)),
            person("Friday", **due(6)),
            person("Next month", **due(30)),
            person("Nothing"),
        ],
        NOW,
    )
    assert {(c.person.name, c.reply, c.status) for c in found.overdue} == {
        ("Late reply", True, "waiting 3 weeks"),
        ("Old but known", True, "waiting 3 months"),
        ("Weeks late", False, "3 weeks late"),
    }
    assert {(c.person.name, c.reply, c.status) for c in found.week} == {
        ("New reply", True, "wrote 2 days ago"),
        ("Today", False, "due today"),
        ("Friday", False, "due Thursday"),
    }
    assert names(found.later) == ["Put off", "Next month"]
    assert found.older == 1
    assert "Today" not in names(lanes([person("Today", **due(0))], NOW).overdue)


def test_no_circle_crowds_out_another() -> None:
    people = [person(f"Work {n}", circle="work", tier=1, **due(-10 - n)) for n in range(6)]
    people += [
        person("Friend", circle="personal", tier=3, **due(-1)),
        person("Peer", circle="network", tier=2, **due(-1)),
        person("Unlabelled", **due(-1)),
    ]
    first = names(lanes(people, NOW).overdue)[:4]
    assert first == ["Work 5", "Peer", "Friend", "Unlabelled"]


def test_initials_and_the_line_of_context() -> None:
    assert [initials(n) for n in ("Dana Example", "Ana de la Cruz", "robin", "✨ 🎈", "")] == [
        "DE",
        "AC",
        "R",
        "?",
        "?",
    ]
    profile = Profile(role="Partner", company="Example Capital", they_help="intros")
    assert context(Person(uuid4(), "D", profile=profile)) == "Partner, Example Capital"
    assert context(Person(uuid4(), "D", profile=Profile(they_help="intros\nmore"))) == "intros"
    assert context(Person(uuid4(), "D", talked=NOW)) == "Last contact 20 Mar 2026"
    assert context(Person(uuid4(), "D")) == "No contact yet"
    assert week_of(TODAY) == date(2026, 3, 16)


def test_the_profile_form_carries_both_kinds_of_help_and_not_the_circle() -> None:
    values = dict.fromkeys(("tier", "company", "role", "met", "tags", "notes"), "")
    values |= {"cadence_days": "", "next_on": "", "they_help": " a ", "i_help": "b"}
    profile = parse_profile(values)
    assert (profile.they_help, profile.i_help, profile.circle, profile.filled) == (
        "a",
        "b",
        "",
        True,
    )
