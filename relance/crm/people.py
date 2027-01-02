"""What the owner keeps about a person, and when that person is due to hear from them."""

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from uuid import UUID

from relance.extraction.schedule import ZONE

# 1 is the highest.
TIERS = {1: "Key", 2: "Important", 3: "Casual"}
CIRCLES = {"personal": "Personal", "work": "Work", "network": "Network"}
MAX_HELP = 1000
SORTS = {
    "name": "Name",
    "tier": "Tier",
    "recent": "Latest contact",
    "quiet": "Longest without contact",
    "reply": "Reply owed first",
    "due": "Due date",
    "items": "Open items",
}
SHOWS = {"": "Everyone", "due": "Due to reach out", "waiting": "Waiting on my reply"}
TIER_FILTERS = {
    "": "Any tier",
    **{str(key): name for key, name in TIERS.items()},
    "none": "No tier",
}
MAX_TAGS = 20
MAX_TAG = 40
MAX_CADENCE = 3650
# Days between contacts when a tier is set and no number of days is.
DEFAULT_CADENCE = {1: 30, 2: 90, 3: 180}
# A message is left this long before it counts as waiting in the lists on the phone.
UNANSWERED_AFTER = timedelta(hours=20)


@dataclass(frozen=True)
class Profile:
    """Everything here is the owner's own, and none of it may be logged."""

    tier: int | None = None
    company: str = field(default="", repr=False)
    role: str = field(default="", repr=False)
    met: str = field(default="", repr=False)
    tags: tuple[str, ...] = field(default=(), repr=False)
    notes: str = field(default="", repr=False)
    cadence_days: int | None = None
    next_on: date | None = None
    # Set by its own buttons, not by the profile form.
    circle: str = ""
    they_help: str = field(default="", repr=False)
    i_help: str = field(default="", repr=False)

    @property
    def filled(self) -> bool:
        return self != Profile()

    @property
    def every(self) -> int | None:
        """Days between contacts: the owner's number, else the one for the tier."""
        return self.cadence_days or DEFAULT_CADENCE.get(self.tier or 0)


FIELDS = frozenset(
    {"tier", "company", "role", "met", "tags", "notes", "cadence_days", "next_on"}
    | {"they_help", "i_help"}
)


def parse_profile(values: dict[str, str]) -> Profile:
    """Read the profile form. Raises ValueError without repeating what was typed."""
    text = {key: values[key].replace("\r\n", "\n").strip() for key in FIELDS}
    if any("\x00" in value for value in text.values()):
        raise ValueError("Invalid profile")
    tags: dict[str, str] = {}
    for part in text["tags"].split(","):
        tag = " ".join(part.split())
        if tag:
            tags.setdefault(tag.casefold(), tag)
    profile = Profile(
        tier=int(text["tier"]) if text["tier"] else None,
        company=text["company"],
        role=text["role"],
        met=text["met"],
        tags=tuple(tags.values()),
        notes=text["notes"],
        cadence_days=int(text["cadence_days"]) if text["cadence_days"] else None,
        next_on=date.fromisoformat(text["next_on"]) if text["next_on"] else None,
        they_help=text["they_help"],
        i_help=text["i_help"],
    )
    if (
        (profile.tier is not None and profile.tier not in TIERS)
        or len(profile.company) > 200
        or len(profile.role) > 200
        or len(profile.met) > 500
        or len(profile.tags) > MAX_TAGS
        or any(len(tag) > MAX_TAG for tag in profile.tags)
        or len(profile.notes) > 4000
        or len(profile.they_help) > MAX_HELP
        or len(profile.i_help) > MAX_HELP
        or (profile.cadence_days is not None and not 1 <= profile.cadence_days <= MAX_CADENCE)
        or (profile.next_on is not None and not 2000 <= profile.next_on.year <= 2100)
    ):
        raise ValueError("Invalid profile")
    return profile


def week_of(today: date) -> date:
    """The Monday of a day's week, which names it."""
    return today - timedelta(days=today.weekday())


def day(moment: datetime) -> date:
    """The day in the owner's time zone."""
    return moment.astimezone(ZONE).date()


def latest(*moments: datetime | None) -> datetime | None:
    return max((moment for moment in moments if moment), default=None)


def due_on(
    profile: Profile,
    last_theirs: datetime | None,
    last_mine: datetime | None,
    today: date,
    later_on: date | None = None,
) -> date | None:
    """The day to reach out: the next date, else the last contact plus `Profile.every` days.

    A next date is spent once the owner has written on or after it. With a cadence and no contact
    on record, the person is due today. Nothing is due before `later_on`, the day the owner put it
    off to.
    """
    due = None
    chosen = profile.next_on
    if chosen is not None and (last_mine is None or day(last_mine) < chosen):
        due = chosen
    elif profile.every is not None:
        last = latest(last_theirs, last_mine)
        due = today if last is None else day(last) + timedelta(days=profile.every)
    return due if due is None or later_on is None else max(due, later_on)


@dataclass(frozen=True)
class Person:
    id: UUID
    name: str = field(repr=False)
    vip: bool = False
    profile: Profile = field(default_factory=Profile)
    last_theirs: datetime | None = None
    last_mine: datetime | None = None
    open_items: int = 0
    due: date | None = None
    # Their latest messages need no reply: the owner reacted to them, or said so.
    settled: bool = False
    # Their first message the owner has not answered.
    since: datetime | None = None
    # When the owner last said they talked, outside any chat.
    talked: datetime | None = None
    # A reply to what they sent is put off until this day.
    snoozed: date | None = None
    ignored: bool = False
    # What waits was once put off with "later", so it is never merely counted as old.
    kept: bool = False

    @property
    def last(self) -> datetime | None:
        return latest(self.last_theirs, self.last_mine, self.talked)

    @property
    def waiting(self) -> bool:
        """They wrote last in a direct chat, and it still needs an answer."""
        return (
            not self.settled
            and self.last_theirs is not None
            and (self.last_mine is None or self.last_theirs > self.last_mine)
        )


def _named(person: Person) -> tuple[str, UUID]:
    return (person.name.casefold(), person.id)


def reach_out(people: Iterable[Person], today: date) -> list[Person]:
    """Everyone due today or overdue: highest tier first, then the longest overdue."""
    return sorted(
        (person for person in people if person.due is not None and person.due <= today),
        key=lambda person: (person.profile.tier or 4, person.due or today, *_named(person)),
    )


def waiting_on_me(people: Iterable[Person], now: datetime) -> list[Person]:
    """Those left unanswered for a while: highest tier first, then the newest wait.

    A wait is measured from their first unanswered message, so writing again does not restart it.
    """
    found = []
    for person in people:
        since = person.since or person.last_theirs
        if person.waiting and since and now - since >= UNANSWERED_AFTER:
            found.append((person.profile.tier or 4, now - since, *_named(person), person))
    return [row[-1] for row in sorted(found, key=lambda row: row[:-1])]


def _reply_first(person: Person) -> tuple[bool, int, float, bool, date]:
    owed = person.waiting and person.snoozed is None
    since = person.since or person.last_theirs
    return (
        not owed,
        (person.profile.tier or 4) if owed else 0,
        since.timestamp() if owed and since else 0.0,
        person.due is None,
        person.due or date.max,
    )


def arrange(
    people: Iterable[Person], today: date, *, term: str, show: str, tier: str, sort: str
) -> list[Person]:
    """Search by name, company or tag, filter, and sort."""
    wanted = term.strip().casefold()
    found = [
        person
        for person in people
        if (
            not wanted
            or any(
                wanted in value.casefold()
                for value in (person.name, person.profile.company, *person.profile.tags)
            )
        )
        and (show != "due" or (person.due is not None and person.due <= today))
        and (show != "waiting" or person.waiting)
        and (not tier or str(person.profile.tier or "none") == tier)
    ]
    found.sort(key=_named)
    if sort == "tier":
        found.sort(key=lambda person: person.profile.tier or 4)
    elif sort == "recent":
        found.sort(key=lambda p: (p.last is None, -p.last.timestamp() if p.last else 0))
    elif sort == "quiet":
        found.sort(key=lambda p: (p.last is None, p.last.timestamp() if p.last else 0))
    elif sort == "reply":
        # Those owed a reply, by tier and longest wait; then everyone else by due date.
        found.sort(key=_reply_first)
    elif sort == "due":
        found.sort(key=lambda person: (person.due is None, person.due or today))
    elif sort == "items":
        found.sort(key=lambda person: -person.open_items)
    return found
