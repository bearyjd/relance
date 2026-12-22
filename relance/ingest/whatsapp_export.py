"""Parse the text of a WhatsApp "Export chat" file. Pure: no files, database or logging.

THE FORMAT IS UNVERIFIED AGAINST A REAL EXPORT. It follows commonly seen iOS and
Android variants; check one real export before trusting the result (DESIGN.md, Q7).

Timestamps are the naive local wall time written in the file, which names no time zone.

The format has no escaping, so some things cannot be told apart:
- A body line that looks like a header of the same platform starts a new message,
  so a sender can forge lines that appear to come from someone else.
- A typed line equal to a media placeholder is reported as media.
- A system notice containing ": " can read as a message from a sender.
- An iOS notice under a chat name is only recognised from a short list of phrases.

Date order is settled without asking only when every header fits exactly one order
and the dates then never go backwards. One body line shaped like a header can still
settle an otherwise ambiguous file if its date keeps that order, silently misdating
every message. An importer must show `date_order` and `decided_by` for confirmation.
A header-shaped line whose stamp is written differently from the first one (date
separator, year width, seconds, AM/PM) is read as body text.
"""

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, datetime, time
from typing import Literal

DateOrder = Literal["dmy", "mdy"]
Platform = Literal["ios", "android"]
Kind = Literal["text", "media", "system"]

MAX_BYTES = 16 * 1024 * 1024
MAX_LINES = 500_000
MAX_MESSAGES = 100_000
MAX_BODY = 65_536
MAX_SENDER = 128

# Byte order mark and bidirectional controls. Zero width joiners stay: emoji need them.
MARKS = "\ufeff\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069"

# Every repetition is bounded and none is nested, so a failed match costs a constant.
_STAMP = (
    r"(?P<first>\d{1,2})(?P<sep>[./-])(?P<second>\d{1,2})(?P=sep)(?P<year>\d{4}|\d{2})"
    r",? {1,2}"
    r"(?P<hour>\d{1,2}):(?P<minute>\d{2})(?::(?P<sec>\d{2}))?"
    r"(?:[ \u00a0\u202f]?(?P<half>[AaPp])(?:\.[ \u00a0\u202f]?[Mm]\.|[Mm]))?"
)
_HEADERS: dict[Platform, re.Pattern[str]] = {
    "ios": re.compile(rf"\[{_STAMP}\] ", re.ASCII),
    "android": re.compile(rf"{_STAMP} - ", re.ASCII),
}
_IOS_MEDIA = frozenset(
    f"{name} omitted"
    for name in ("image", "video", "audio", "sticker", "GIF", "document", "Contact card")
)
_ANDROID_MEDIA = "<Media omitted>"


class ExportError(ValueError):
    """The file cannot be parsed. Messages never quote the file."""


@dataclass(frozen=True)
class Message:
    sent_at: datetime
    sender: str | None = field(repr=False)  # None for a system line
    body: str = field(repr=False)  # a media body is the placeholder, then any caption
    kind: Kind


@dataclass(frozen=True)
class Export:
    platform: Platform
    date_order: DateOrder
    messages: tuple[Message, ...]
    decided_by: tuple[str, ...]  # dates as written that only fit `date_order`
    folded: int  # header-shaped lines kept as body text: no such date in this order


@dataclass(frozen=True)
class AmbiguousDateOrder:
    """The order is not settled safely. Ask the owner, then parse with `date_order`."""

    samples: tuple[str, ...]  # dates exactly as written, for the question


@dataclass
class _Entry:
    stamp: re.Match[str]
    clock: time
    dmy: date | None
    mdy: date | None
    line: str  # the whole header line, for when it turns out to be body text
    lines: list[str]
    length: int


def _date(year: int, month: int, day: int) -> date | None:
    try:
        return date(year, month, day)
    except ValueError:
        return None


def _entry(platform: Platform, line: str) -> _Entry | None:
    """The line as the start of a message, or None if it is not a header."""
    bare = line.lstrip(MARKS)
    found = _HEADERS[platform].match(bare)
    if found is None:
        return None
    hour, minute, second = int(found["hour"]), int(found["minute"]), int(found["sec"] or 0)
    if found["half"]:
        if not 1 <= hour <= 12:
            return None
        hour = hour % 12 + (12 if found["half"] in "Pp" else 0)
    if hour > 23 or minute > 59 or second > 59:
        return None
    first, second_part, year = int(found["first"]), int(found["second"]), int(found["year"])
    if len(found["year"]) == 2:
        year += 2000
    dmy, mdy = _date(year, second_part, first), _date(year, first, second_part)
    if dmy is None and mdy is None:
        return None
    rest = bare[found.end() :]
    return _Entry(found, time(hour, minute, second), dmy, mdy, line, [rest], len(rest))


def _style(entry: _Entry) -> tuple[str, int, bool, bool]:
    """How the stamp is written. One export writes every header the same way."""
    stamp = entry.stamp
    return stamp["sep"], len(stamp["year"]), stamp["sec"] is None, stamp["half"] is None


def _entries(lines: list[str]) -> tuple[Platform, list[_Entry]]:
    """Group lines into messages. The first header decides the platform and stamp style."""
    start = next((i for i, line in enumerate(lines) if line.strip(MARKS + " \r")), None)
    if start is None:
        raise ExportError("the file has no messages")
    platform: Platform = "ios" if lines[start].lstrip(MARKS).startswith("[") else "android"
    entries: list[_Entry] = []
    for line in lines[start:]:
        line = line.removesuffix("\r")
        found = _entry(platform, line)
        if found is not None and (not entries or _style(found) == _style(entries[0])):
            if len(entries) >= MAX_MESSAGES:
                raise ExportError("too many messages")
            entries.append(found)
        elif entries:
            entries[-1].lines.append(line)
            entries[-1].length += len(line) + 1
        else:
            raise ExportError("the file does not start like a WhatsApp export")
        if entries[-1].length > MAX_BODY:
            raise ExportError("a message is too long")
    return platform, entries


def _on(entry: _Entry, order: DateOrder) -> date | None:
    return entry.dmy if order == "dmy" else entry.mdy


def _in_order(entries: list[_Entry], order: DateOrder) -> bool:
    """Every header has a date in this order and the dates never go backwards."""
    previous = date.min
    for entry in entries:
        sent_on = _on(entry, order)
        if sent_on is None or sent_on < previous:
            return False
        previous = sent_on
    return True


def _written(entries: Iterable[_Entry]) -> tuple[str, ...]:
    """Up to three distinct dates, exactly as written."""
    samples: dict[str, None] = {}
    for entry in entries:
        stamp = entry.stamp
        samples[stamp["sep"].join((stamp["first"], stamp["second"], stamp["year"]))] = None
        if len(samples) == 3:
            break
    return tuple(samples)


def _keep(entries: list[_Entry], order: DateOrder) -> list[tuple[_Entry, date]]:
    """Date each message. A header with no date in this order was body text."""
    kept: list[tuple[_Entry, date]] = []
    folded = 0
    for entry in entries:
        sent_on = _on(entry, order)
        if sent_on is not None:
            kept.append((entry, sent_on))
            continue
        folded += 1
        # Mostly misfits means the wrong order, not a few odd lines in a body.
        if not kept or 2 * folded > len(entries):
            raise ExportError("the dates do not fit that order")
        previous = kept[-1][0]
        previous.length += len(entry.line) - len(entry.lines[0]) + entry.length + 1
        if previous.length > MAX_BODY:
            raise ExportError("a message is too long")
        previous.lines += [entry.line, *entry.lines[1:]]
    return kept


def _ios_notice(body: str) -> bool:
    """A notice iOS files under the chat name. It starts with a direction mark."""
    return body.startswith("Messages and calls are end-to-end encrypted") or (
        "\n" not in body
        and (
            body.endswith((" created this group", " added you", " left"))
            or any(
                phrase in body
                for phrase in (
                    " created group ",
                    " added ",
                    " changed the subject ",
                    " changed this group's icon",
                )
            )
        )
    )


def _message(platform: Platform, entry: _Entry, sent_on: date) -> Message:
    head = entry.lines[0]
    split = head.find(": ", 0, MAX_SENDER + 2)
    sender: str | None = None
    if split >= 0:
        sender = head[:split].strip(MARKS + " \u00a0\u202f") or None
        # `changed the subject to "Re: lunch"` is a notice, not a sender.
        if sender is not None and platform == "android" and sender.count('"') % 2:
            sender = None
    first = head if sender is None else head[split + 2 :]
    marked = first.startswith("\u200e")
    body = "\n".join([first.lstrip(MARKS), *entry.lines[1:]]).rstrip("\n")
    placeholder = body.partition("\n")[0].rstrip(MARKS + " ")
    kind: Kind = "text"
    if sender is None:
        kind = "system"
    elif platform == "android":
        if placeholder == _ANDROID_MEDIA or placeholder.endswith(" (file attached)"):
            kind = "media"
    else:
        # A caption can precede the placeholder on the same line, behind a mark.
        tail = body.rpartition("\u200e")[2]
        if (
            placeholder in _IOS_MEDIA
            or tail in _IOS_MEDIA
            or (tail.startswith("<attached: ") and tail.endswith(">"))
        ):
            kind = "media"
        elif marked and _ios_notice(body):
            sender, kind = None, "system"
    return Message(datetime.combine(sent_on, entry.clock), sender, body, kind)


def parse_export(
    data: bytes, *, date_order: DateOrder | None = None
) -> Export | AmbiguousDateOrder:
    """Parse a whole export. `date_order` is the owner's answer to an ambiguous file."""
    if len(data) > MAX_BYTES:
        raise ExportError("the file is too large")
    if data.count(b"\n") >= MAX_LINES:
        raise ExportError("the file has too many lines")
    if b"\0" in data:
        raise ExportError("the file is not text")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ExportError("the file is not UTF-8") from None

    # Split on newlines only: str.splitlines would also break on U+2028 inside a body.
    platform, entries = _entries(text.split("\n"))
    orders: tuple[DateOrder, DateOrder] = ("dmy", "mdy")
    fits = [o for o in orders if all(_on(entry, o) is not None for entry in entries)]
    if date_order is not None:
        order = date_order
    elif len(fits) == 2 and all(entry.dmy == entry.mdy for entry in entries):
        order = "dmy"
    elif len(fits) == 1 and _in_order(entries, fits[0]):
        order = fits[0]
    else:
        return AmbiguousDateOrder(_written(e for e in entries if e.dmy != e.mdy))

    other: DateOrder = "mdy" if order == "dmy" else "dmy"
    kept = _keep(entries, order)
    return Export(
        platform,
        order,
        tuple(_message(platform, entry, sent_on) for entry, sent_on in kept),
        decided_by=_written(entry for entry, _ in kept if _on(entry, other) is None),
        folded=len(entries) - len(kept),
    )
