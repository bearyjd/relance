"""Who is waiting on the owner, and who is due to hear from them, as lines for a phone.

Only names, tiers and dates are read, never message text. The one link in a line is to that
person's page on the owner's own web UI.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

import psycopg
from psycopg.rows import dict_row

from relance.crm.people import TIERS, Person, Profile, day, due_on, reach_out, waiting_on_me

from .highlights import plain

LISTED = 5  # People in each list.
MAX_NAME = 40
# An untiered wait older than this is counted, not listed, so that a backlog hides nothing new.
OLD_AFTER = timedelta(days=30)


@dataclass(frozen=True)
class FollowUps:
    now: datetime
    waiting: tuple[Person, ...] = ()
    due: tuple[Person, ...] = ()
    # The number the owner types, for each person who can be shown.
    numbers: Mapping[UUID, int] = field(default_factory=dict)


def _since(person: Person, now: datetime) -> datetime:
    return person.since or person.last_theirs or now


def _split(waiting: tuple[Person, ...], now: datetime) -> tuple[list[Person], int]:
    """Those who get a line, and how many are too old for one."""
    listed = [p for p in waiting if p.profile.tier or now - _since(p, now) <= OLD_AFTER]
    return listed, len(waiting) - len(listed)


def person_from(row: Mapping[str, Any], today: date) -> Person:
    """One row of `crm.follow_people()`, with the day they are due."""
    profile = Profile(tier=row["tier"], cadence_days=row["cadence_days"], next_on=row["next_on"])
    return Person(
        row["contact_id"],
        row["name"],
        profile=profile,
        last_theirs=row["last_theirs"],
        last_mine=row["last_mine"],
        due=due_on(profile, row["last_theirs"], row["last_mine"], today, row["later_on"]),
        settled=row["settled"],
        since=row["waiting_since"],
    )


def read(connection: psycopg.Connection[Any], now: datetime) -> FollowUps:
    """Read both lists, and give a number to everyone who may be shown."""
    today = day(now)
    people = []
    with connection.cursor(row_factory=dict_row) as cursor:
        for row in cursor.execute("SELECT * FROM crm.follow_people()"):
            if row["reachable"] and not row["ignored"]:
                people.append(person_from(row, today))
        waiting = tuple(waiting_on_me(people, now))
        # Someone whose message is unanswered is not also asked to be written to.
        due = tuple(reach_out((person for person in people if not person.waiting), today))
        shown = [person.id for person in (*_split(waiting, now)[0][:LISTED], *due[:LISTED])]
        numbers = {}
        if shown:
            for row in cursor.execute("SELECT * FROM crm.relay_number_people(%s)", (shown,)):
                numbers[row["contact_id"]] = row["ref"]
    return FollowUps(now, waiting, due, numbers)


def page_origin(origin: str) -> str | None:
    """The address for links to people, or None for one that a phone could not open."""
    host = urlsplit(origin).hostname or ""
    return None if host in {"localhost", "::1"} or host.startswith("127.") else origin


def _days(number: int) -> str:
    return "1 day" if number == 1 else f"{number} days"


def _waiting(person: Person, now: datetime) -> str:
    return f"{_days(max(1, (day(now) - day(_since(person, now))).days))} waiting"


def _due(person: Person, now: datetime) -> str:
    late = (day(now) - (person.due or day(now))).days
    return f"{_days(late)} overdue" if late > 0 else "due today"


def _lines(people: FollowUps, origin: str | None, cap: int) -> str:
    lines: list[str] = []
    waiting, older = _split(people.waiting, people.now)
    for title, rows, old, when, more in (
        ("Waiting on you (skip N: no reply needed)", waiting, older, _waiting, "?show=waiting"),
        (
            "Reach out (skip N: later; key N, important N, casual N set the tier)",
            people.due,
            0,
            _due,
            "/reach-out",
        ),
    ):
        if not rows and not old:
            continue
        lines.append(f"{title}:")
        shown = [person for person in rows[:cap] if person.id in people.numbers]
        for person in shown:
            tier = f" ({TIERS[person.profile.tier]})" if person.profile.tier else ""
            number = people.numbers[person.id]
            name = plain(person.name, MAX_NAME)
            lines.append(f"{number}. {name}{tier}, {when(person, people.now)}")
            if origin:
                lines.append(f"{origin}/p/{number}")
        link = f": {origin}/contacts{more}" if origin else ""
        if hidden := len(rows) - len(shown):
            lines.append(f"and {hidden} more{link}")
        if old:
            lines.append(f"and {old} older{link}")
    return "\n".join(lines)


def render(people: FollowUps, origin: str, room: int) -> str:
    """Both lists in at most `room` characters, or nothing if both are empty."""
    link = page_origin(origin)
    for cap in range(LISTED, -1, -1):
        text = _lines(people, link, cap)
        if len(text) <= room:
            return text
    return ""
