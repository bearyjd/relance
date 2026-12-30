"""The People list: due dates, filters, sorting and the profile form, with invented people."""

from datetime import UTC, date, datetime, timedelta
from uuid import UUID

import pytest

from relance.crm.people import (
    FIELDS,
    Person,
    Profile,
    arrange,
    due_on,
    parse_profile,
    reach_out,
)

TODAY = date(2026, 3, 10)


def moment(day: int) -> datetime:
    return datetime(2026, 3, day, 12, tzinfo=UTC)


def test_the_next_date_comes_before_the_cadence_until_the_owner_has_written() -> None:
    profile = Profile(cadence_days=7, next_on=date(2026, 3, 8))
    assert due_on(profile, None, None, TODAY) == date(2026, 3, 8)
    assert due_on(profile, moment(9), moment(7), TODAY) == date(2026, 3, 8)
    # Written on the day: the cadence takes over from the last contact, either way.
    assert due_on(profile, moment(9), moment(8), TODAY) == date(2026, 3, 16)
    assert due_on(Profile(next_on=date(2026, 3, 8)), None, moment(9), TODAY) is None


def test_a_cadence_counts_from_the_last_contact_and_from_today_without_one() -> None:
    assert due_on(Profile(cadence_days=30), moment(1), None, TODAY) == date(2026, 3, 31)
    assert due_on(Profile(cadence_days=30), None, None, TODAY) == TODAY
    assert due_on(Profile(), moment(1), moment(1), TODAY) is None


def test_the_day_of_a_message_is_the_owners(monkeypatch: pytest.MonkeyPatch) -> None:
    from zoneinfo import ZoneInfo

    monkeypatch.setattr("relance.crm.people.ZONE", ZoneInfo("America/New_York"))
    late = datetime(2026, 3, 10, 2, tzinfo=UTC)  # the evening before in New York
    assert due_on(Profile(cadence_days=1), late, None, TODAY) == date(2026, 3, 10)


def person(number: int, name: str, **values: object) -> Person:
    return Person(UUID(int=number), name, **values)  # type: ignore[arg-type]


PEOPLE = [
    person(1, "Avery", profile=Profile(tier=3), due=TODAY, last_theirs=moment(9)),
    person(
        2,
        "blair",
        profile=Profile(tier=1, company="Example Works"),
        due=TODAY - timedelta(days=1),
        last_mine=moment(5),
        open_items=2,
    ),
    person(3, "Casey", profile=Profile(tags=("Climbing",)), due=TODAY + timedelta(days=1)),
    person(4, "Drew", due=TODAY - timedelta(days=9), last_theirs=moment(2), last_mine=moment(3)),
]


def names(found: list[Person]) -> list[str]:
    return [entry.name for entry in found]


def test_reach_out_holds_who_is_due_highest_tier_first() -> None:
    assert names(reach_out(PEOPLE, TODAY)) == ["blair", "Avery", "Drew"]


@pytest.mark.parametrize(
    ("values", "expected"),
    [
        ({}, ["Avery", "blair", "Casey", "Drew"]),
        ({"term": "WORKS"}, ["blair"]),
        ({"term": "climb"}, ["Casey"]),
        ({"term": "dre"}, ["Drew"]),
        ({"show": "due"}, ["Avery", "blair", "Drew"]),
        ({"show": "waiting"}, ["Avery"]),
        ({"tier": "1"}, ["blair"]),
        ({"tier": "none"}, ["Casey", "Drew"]),
        ({"sort": "tier"}, ["blair", "Avery", "Casey", "Drew"]),
        ({"sort": "recent"}, ["Avery", "blair", "Drew", "Casey"]),
        ({"sort": "quiet"}, ["Drew", "blair", "Avery", "Casey"]),
        ({"sort": "due"}, ["Drew", "blair", "Avery", "Casey"]),
        ({"sort": "items"}, ["blair", "Avery", "Casey", "Drew"]),
    ],
)
def test_the_list_is_searched_filtered_and_sorted(
    values: dict[str, str], expected: list[str]
) -> None:
    chosen = {"term": "", "show": "", "tier": "", "sort": "name"} | values
    assert names(arrange(PEOPLE, TODAY, **chosen)) == expected


def form(**values: str) -> dict[str, str]:
    return dict.fromkeys(FIELDS, "") | values


def test_the_profile_form_is_tidied() -> None:
    assert parse_profile(form()) == Profile()
    assert not Profile().filled
    read = parse_profile(
        form(tags=" mentor,  old   friend , Mentor,", notes="one\r\ntwo ", next_on="2026-04-01")
    )
    assert read.tags == ("mentor", "old friend")
    assert (read.notes, read.next_on) == ("one\ntwo", date(2026, 4, 1))
    assert read.filled


@pytest.mark.parametrize(
    "values",
    [
        {"tier": "0"},
        {"tier": "high"},
        {"company": "x" * 201},
        {"met": "x" * 501},
        {"notes": "x" * 4001},
        {"notes": "a\x00b"},
        {"tags": "x" * 41},
        {"tags": ",".join(str(number) for number in range(21))},
        {"cadence_days": "0"},
        {"cadence_days": "3651"},
        {"next_on": "soon"},
        {"next_on": "1999-12-31"},
    ],
)
def test_a_profile_out_of_bounds_is_refused(values: dict[str, str]) -> None:
    with pytest.raises(ValueError, match=r".") as refused:
        parse_profile(form(**values))
    assert "x" * 41 not in str(refused.value)
