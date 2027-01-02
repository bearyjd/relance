"""Parse one Note to Self message against the fixed command grammar, without acting on it.

The whole message must match; anything else is None and gets no reply. The caller supplies
the clock and the owner's time zone, and decides whether a parsed command may run.
"""

import re
import unicodedata
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from enum import StrEnum
from zoneinfo import ZoneInfo

MAX_COMMAND = 200
MAX_NOTE = 4000  # The limit on a contact note body.

# Local wall-clock times behind the WHEN words. Dates and counts wake in the morning,
# as quiet hours end and before the digest.
MORNING = time(7, 0)
TODAY = time(17, 0)
TONIGHT = time(20, 0)

WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


class Verb(StrEnum):
    DONE = "done"
    SNOOZE = "snooze"
    WHY = "why"
    WHO = "who"
    OPEN = "open"
    DIGEST = "digest"
    APPROVE = "approve"
    REJECT = "reject"
    NOTE = "note"
    FIND = "find"
    IGNORE = "ignore"
    DRAFT = "draft"
    PEOPLE = "people"
    SKIP = "skip"
    # Each sets the tier of that name.
    KEY = "key"
    IMPORTANT = "important"
    CASUAL = "casual"
    TALKED = "talked"
    WRITE = "write"


class Quoted(StrEnum):
    """What a command quotes. Only a typed one may be taken as the state when it was written."""

    NOTHING = "nothing"
    RELAY = "relay"
    # Not a message the relay knows it sent. It may still be one that was never confirmed.
    UNKNOWN = "unknown"


BARE = frozenset({Verb.OPEN, Verb.DIGEST, Verb.PEOPLE})
NUMBERED = frozenset({Verb.DONE, Verb.WHY, Verb.APPROVE, Verb.REJECT, Verb.DRAFT})
# A person's number never changes, so it is always typed, quoted reply or not.
PERSONAL = frozenset({Verb.SKIP, Verb.KEY, Verb.IMPORTANT, Verb.CASUAL, Verb.TALKED, Verb.WRITE})
ALIASES = {"later": Verb.SKIP.value}
TEXTUAL = frozenset({Verb.WHO, Verb.NOTE, Verb.FIND, Verb.IGNORE})

# re.ASCII keeps case-insensitive matching from accepting look-alikes such as the Kelvin
# sign for "k" or the long s for "s".
FLAGS = re.ASCII | re.IGNORECASE
HEAD = re.compile(r" *([a-z]+)(?: +(.*?))? *", FLAGS)
REF = re.compile(r"[1-9][0-9]{0,17}", FLAGS)  # Always fits a PostgreSQL bigint.
SNOOZE = re.compile(r"(?:([1-9][0-9]{0,17}) +)?([a-z0-9-]+)", FLAGS)
COUNT = re.compile(r"([1-9][0-9]{0,2})([dw])", FLAGS)
ISO_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", FLAGS)


@dataclass(frozen=True)
class Command:
    verb: Verb
    # None only for a quote-reply that left the number to the quoted highlight.
    ref: int | None = None
    # Snooze only, in UTC. It can be in the past ("today" said at night, an old date).
    until: datetime | None = None
    # who, note, find and ignore only.
    text: str | None = field(default=None, repr=False)
    # When the owner wrote it and what it quotes, set by the relay once it accepts the command.
    written: datetime | None = field(default=None, compare=False)
    quoted: Quoted = field(default=Quoted.NOTHING, compare=False)


def _day(word: str, today: date) -> tuple[date, time] | None:
    if word == "today":
        return today, TODAY
    if word == "tonight":
        return today, TONIGHT
    if word == "tomorrow":
        return today + timedelta(days=1), MORNING
    if word in WEEKDAYS:
        # The next such day: naming today's weekday means a week from now.
        ahead = (WEEKDAYS.index(word) - today.weekday() - 1) % 7 + 1
        return today + timedelta(days=ahead), MORNING
    if count := COUNT.fullmatch(word):
        days = int(count[1]) * (7 if count[2] == "w" else 1)
        return today + timedelta(days=days), MORNING
    if ISO_DATE.fullmatch(word):
        return date.fromisoformat(word), MORNING
    return None


def parse_when(word: str, *, now: datetime, zone: ZoneInfo) -> datetime | None:
    """Return the instant a WHEN word names, or None if it is not one."""
    if now.utcoffset() is None:
        raise ValueError("Parsing needs an aware clock")
    if not word.isascii():
        return None
    try:
        found = _day(word.lower(), now.astimezone(zone).date())
        if found is None:
            return None
        return datetime.combine(*found, tzinfo=zone).astimezone(UTC)
    except (ValueError, OverflowError):  # No such date, or beyond the calendar.
        return None


def parse(text: str, *, now: datetime, zone: ZoneInfo, quoted: bool = False) -> Command | None:
    """Return the command the whole message spells, or None.

    `quoted` marks a quote-reply to a highlight, where the number may be left out.
    """
    if now.utcoffset() is None:
        raise ValueError("Parsing needs an aware clock")
    # Commands are one line: no control characters, line separators or lone surrogates.
    if len(text) > MAX_NOTE + MAX_COMMAND or any(
        unicodedata.category(char) in {"Cc", "Cs", "Zl", "Zp"} for char in text
    ):
        return None
    head = HEAD.fullmatch(text)
    if head is None:
        return None
    word = head[1].lower()
    word = ALIASES.get(word, word)
    if word not in Verb:
        return None
    verb = Verb(word)
    rest = head[2] or ""
    if verb != Verb.NOTE and len(text) > MAX_COMMAND:
        return None

    if verb in BARE:
        return None if rest else Command(verb)
    if verb in PERSONAL:
        return Command(verb, ref=int(rest)) if REF.fullmatch(rest) else None
    if verb in TEXTUAL:
        if not rest.strip() or (verb == Verb.NOTE and len(rest) > MAX_NOTE):
            return None
        return Command(verb, text=rest)
    if verb in NUMBERED:
        if not rest:
            return Command(verb) if quoted else None
        return Command(verb, ref=int(rest)) if REF.fullmatch(rest) else None

    snooze = SNOOZE.fullmatch(rest)
    if snooze is None or (snooze[1] is None and not quoted):
        return None
    until = parse_when(snooze[2], now=now, zone=zone)
    if until is None:
        return None
    return Command(verb, ref=None if snooze[1] is None else int(snooze[1]), until=until)
