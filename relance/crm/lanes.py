"""The home screen: who to get back to, in three lanes, with every circle represented."""

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from uuid import UUID

from relance.crm.people import UNANSWERED_AFTER, Person, day

# A reply owed longer than this, or a date gone by, is overdue.
LATE_REPLY = timedelta(days=7)
# An older wait for someone with no tier, circle or VIP mark, never put off, is only counted.
OLD_AFTER = timedelta(days=30)


@dataclass(frozen=True)
class Card:
    person: Person = field(repr=False)
    reply: bool  # they are waiting on the owner; otherwise the owner is due to reach out
    status: str
    urgency: float  # smaller comes first within a tier


@dataclass(frozen=True)
class Lanes:
    overdue: list[Card]
    week: list[Card]
    later: list[Card]
    older: int = 0  # unanswered for long, and in no lane


def _ago(days: int) -> str:
    if days < 14:
        return "1 day" if days == 1 else f"{days} days"
    if days < 60:
        return f"{days // 7} weeks"
    return f"{days // 30} months"


def wrote(moment: datetime, today: date) -> str:
    days = (today - day(moment)).days
    if days <= 1:
        return "wrote today" if days <= 0 else "wrote yesterday"
    return f"wrote {_ago(days)} ago"


def _due_status(due: date, today: date) -> str:
    late = (today - due).days
    if late > 0:
        return f"{_ago(late)} late"
    if late == 0:
        return "due today"
    return f"due {due:%A}" if late > -7 else f"due {due.day} {due:%b}"


def mixed(cards: list[Card]) -> list[Card]:
    """Order by tier and urgency, taking the circles in turn so that none crowds out another."""
    ordered = sorted(
        cards,
        key=lambda card: (
            card.person.profile.tier or 4,
            not card.reply,
            card.urgency,
            card.person.name.casefold(),
            card.person.id,
        ),
    )
    circles: dict[str, list[Card]] = {}  # in the order of each circle's first card
    for card in ordered:
        circles.setdefault(card.person.profile.circle, []).append(card)
    turns = list(circles.values())
    longest = max(map(len, turns), default=0)
    return [turn[i] for i in range(longest) for turn in turns if i < len(turn)]


def lanes(people: Iterable[Person], now: datetime, *, left_out: UUID | None = None) -> Lanes:
    """Put each person in one lane at most. A reply owed comes before being due."""
    today = day(now)
    overdue: list[Card] = []
    week: list[Card] = []
    later: list[Card] = []
    older = 0
    for person in people:
        if person.ignored or person.id == left_out:
            continue
        if person.snoozed is not None and person.waiting:
            back = f"back {person.snoozed.day} {person.snoozed:%b}"
            later.append(Card(person, True, back, person.snoozed.toordinal()))
        elif person.waiting:
            since = person.since or person.last_theirs
            if since is None or person.last_theirs is None or now - since < UNANSWERED_AFTER:
                continue
            age = now - since
            known = person.profile.tier or person.profile.circle or person.vip or person.kept
            if age > OLD_AFTER and not known:
                older += 1
            elif age > LATE_REPLY or person.kept:
                status = f"waiting {_ago(age.days)}"
                overdue.append(Card(person, True, status, -age.total_seconds()))
            else:
                status = wrote(person.last_theirs, today)
                week.append(Card(person, True, status, -age.total_seconds()))
        elif person.due is not None:
            card = Card(person, False, _due_status(person.due, today), person.due.toordinal())
            ahead = (person.due - today).days
            (overdue if ahead < 0 else week if ahead < 7 else later).append(card)
    return Lanes(mixed(overdue), mixed(week), mixed(later), older)


def initials(name: str) -> str:
    """Up to two letters for the circle beside a name. A name is chosen by its sender."""
    found = [next((c for c in word if c.isalnum()), "") for word in name.split()]
    letters = [letter for letter in found if letter]
    if len(letters) > 2:
        letters = [letters[0], letters[-1]]
    return "".join(letters).upper()[:2] or "?"


def context(person: Person) -> str:
    """One line about them, from the owner's own profile, else when they were last in touch."""
    profile = person.profile
    work = ", ".join(value for value in (profile.role, profile.company) if value)
    for value in (work, profile.they_help, profile.met, ", ".join(profile.tags), profile.notes):
        if value.strip():
            return value.strip().splitlines()[0]
    last = person.last
    return f"Last contact {day(last).day} {day(last):%b %Y}" if last else "No contact yet"
