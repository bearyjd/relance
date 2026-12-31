"""Decide when each highlight is due and what it says.

Everything here is pure: the caller supplies the time and the rows. Highlights carry names,
summaries and dates only, and the links in them are to the owner's own web UI.
"""

import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from typing import TYPE_CHECKING
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from relance.channels import channel_tag

from .store import Draft, Highlight, Item, Ref, Snapshot

if TYPE_CHECKING:
    from .follow_ups import FollowUps

MAX_NAME = 40
MAX_SUMMARY = 160
ITEM_ROOM = 500  # Kept for items in a digest that also lists people.
LINK = "[link]"
MAX_SOURCE = 4000  # Characters of other people's text that are looked at.
# A token holding any of these is replaced whole. Phones also link bare domains, so anything
# shaped like one goes too, except a name ending in a common file type that is no domain.
URL = re.compile(
    r"://|\bwww\.|\b(?:mailto|sms|tel):"
    r"|[\w\u0080-\U0010ffff][.\u3002](?!(?:csv|docx?|gif|jpe?g|pdf|png|pptx?|txt|xlsx?)(?!\w))[^\W\d_]{2,}"
    r"|[.\u3002]xn--"
    r"|\b\d{1,3}(?:\.\d{1,3}){3}\b",
    re.IGNORECASE,
)
# Chinese and Japanese end a sentence with U+3002 and put no space after it, and a phone may read
# that stop as a dot. A space is added after it, so no domain can form across it and the next
# sentence is not taken for a top-level domain. Two places keep it as it is: between ASCII, as in
# a typed host name, which URL then judges, and before a closing quote or bracket.
STOP = re.compile(
    r"\u3002(?![)\]\u2019\u201d\u3009\u300b\u300d\u300f\u3011])(?!(?<=[a-z0-9-].)[a-z]{2})",
    re.IGNORECASE,
)
# Characters Unicode draws as nothing (Default_Ignorable_Code_Point) that are not format
# characters: joiners, variation selectors, letter fillers and reserved ones.
INVISIBLE = re.compile(
    r"[\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180f\u2065\u3164\ufe00-\ufe0f\uffa0\ufff0-\ufff8"
    r"\U000e0000-\U000e0fff]"
)


@dataclass(frozen=True)
class Rules:
    """The owner's choices from docs/DECISIONS.md, then the remaining defaults."""

    zone: ZoneInfo
    digest: time = time(7, 30)
    quiet_start: time = time(21, 0)
    quiet_end: time = time(7, 0)
    daily_cap: int = 12
    batch: timedelta = timedelta(minutes=5)

    stale: time = time(12, 0)
    candidates: time = time(17, 0)
    weekly: time = time(18, 0)
    weekly_day: int = 6  # Sunday
    digest_items: int = 5
    weekly_items: int = 10
    stale_after: timedelta = timedelta(days=7)
    # An ask older than this is no longer news. Longer than any quiet night after a full day.
    alert_within: timedelta = timedelta(hours=48)

    def __post_init__(self) -> None:
        if any(map(self._quiet, (self.digest, self.stale, self.candidates, self.weekly))):
            raise ValueError("A highlight is scheduled inside quiet hours")

    def _quiet(self, at: time) -> bool:
        if self.quiet_start <= self.quiet_end:
            return self.quiet_start <= at < self.quiet_end
        return at >= self.quiet_start or at < self.quiet_end

    def quiet(self, now: datetime) -> bool:
        return self._quiet(now.astimezone(self.zone).time())

    def day_start(self, now: datetime) -> datetime:
        local = now.astimezone(self.zone).date()
        return datetime.combine(local, time(), self.zone).astimezone(UTC)

    def slot(self, kind: Highlight, now: datetime) -> str | None:
        """Name the latest occurrence that is due, or None.

        The name is a local date, so a repeated hour cannot make a second occurrence, and a
        skipped hour maps to the instant the clocks moved to. A missed daily highlight is sent
        late the same day. A missed weekly review stays due until the next one.
        """
        today = now.astimezone(self.zone).date()
        at = {
            "digest": self.digest,
            "stale": self.stale,
            "candidates": self.candidates,
            "weekly": self.weekly,
        }[kind]
        days = [0]
        if kind == "weekly":
            latest = (today.weekday() - self.weekly_day) % 7
            days = [latest, latest + 7]
        for back in days:
            day = today - timedelta(days=back)
            # Compared in UTC: Python ignores the offset between two times in one zone.
            if datetime.combine(day, at, self.zone).astimezone(UTC) <= now.astimezone(UTC):
                return day.isoformat()
        return None


def web_origin(value: str) -> str:
    """Check the owner's configured address for the links in highlights."""
    parts = urlsplit(value)
    if (
        parts.scheme not in {"http", "https"}
        or not parts.hostname
        or f"{parts.scheme}://{parts.netloc}" != value
        or "@" in parts.netloc
        or not 0 < len(value) <= 120
        or any(not 33 <= ord(char) <= 126 for char in value)
    ):
        raise ValueError("RELANCE_WEB_ORIGIN must be an http or https origin without a path")
    return value


def _linked(word: str) -> bool:
    """Say whether a phone could turn this word into a link.

    Many scripts write vowels as combining marks, which are not letters to a regular expression,
    so a domain is also looked for with the marks taken out.
    """
    bare = "".join(char for char in word if not unicodedata.category(char).startswith("M"))
    return any(URL.search(form) for form in (word, bare))


def plain(text: str, limit: int) -> str:
    """Put other people's text on one line without links or invisible characters."""
    text = INVISIBLE.sub("", unicodedata.normalize("NFKC", text[:MAX_SOURCE]))
    text = "".join(
        " " if unicodedata.category(char) == "Cc" else char
        for char in text
        if unicodedata.category(char) not in {"Cf", "Cs"}
    )
    words = [LINK if _linked(word) else word for word in STOP.sub("\u3002 ", text).split()]
    joined = " ".join(words)
    return joined if len(joined) <= limit else joined[: limit - 1].rstrip() + "…"


def _item(item: Item, now: datetime, zone: ZoneInfo, origin: str) -> str:
    due = ""
    if item.due_at is not None:
        day = item.due_at.astimezone(zone).date()
        today = now.astimezone(zone).date()
        due = " (due today)" if day == today else f" (due {day.day} {day:%b})"
    name, summary = plain(item.name, MAX_NAME), plain(item.summary, MAX_SUMMARY)
    return f"{item.ref}. {channel_tag(item.channel)}{name}: {summary}{due}\n{origin}/i/{item.ref}"


def _fit(title: str, blocks: Sequence[str], total: int, more: str, room: int) -> tuple[str, int]:
    """Join as many blocks as fit, and count the rest in a last line."""
    text, shown = title, 0
    reserve = len(f"\n+{total} more: {more}")
    for block in blocks:
        last = shown + 1 == total
        if len(text) + 1 + len(block) + (0 if last else reserve) > room:
            break
        text += "\n" + block
        shown += 1
    if shown < total:
        text += f"\n+{total - shown} more: {more}"
    return text, shown


def _count(number: int, noun: str) -> str:
    return f"{number} {noun}" if number == 1 else f"{number} {noun}s"


@dataclass(frozen=True)
class Composer:
    rules: Rules
    origin: str
    room: int  # Characters left for text once the relay has added its tag.

    def compose(
        self, kind: Highlight, now: datetime, seen: Snapshot, people: "FollowUps | None" = None
    ) -> Draft | None:
        """Write one highlight, or None when there is nothing to say."""
        if kind == "candidates":
            return self._candidates(seen)
        items: Sequence[Item] = seen.items
        zone = self.rules.zone
        keys: tuple[str, ...] = ()
        total = None
        if kind == "digest":
            today = now.astimezone(zone).date()
            due = [i for i in items if i.due_at and i.due_at.astimezone(zone).date() == today]
            oldest = [i for i in items if i not in due][: self.rules.digest_items]
            title, total = f"Digest: {len(items)} open, {len(due)} due today", len(items)
            items = due + oldest
        elif kind == "alert":
            items = [
                item
                for item in items
                if item.kind == "ask"
                and (item.vip or item.due_at is not None)
                and str(item.ref) not in seen.told
            ]
            # The oldest one opens the batch; everything that arrived meanwhile joins it.
            if not items or min(item.created_at for item in items) + self.rules.batch > now:
                return None
            title, keys = f"{_count(len(items), 'new ask')}", tuple(str(i.ref) for i in items)
        elif kind == "stale":
            # Keyed by the last change, so an item is mentioned again only if it moved and
            # then went quiet once more.
            stale = {
                f"{item.ref}@{item.updated_at.astimezone(UTC).isoformat()}": item
                for item in items
                if item.updated_at <= now - self.rules.stale_after
            }
            stale = {key: item for key, item in stale.items() if key not in seen.told}
            items, keys = list(stale.values()), tuple(stale)
            title = f"Quiet for {self.rules.stale_after.days} days: {_count(len(items), 'item')}"
        else:
            waiting = sum(item.kind == "waiting_on_them" for item in items)
            title = (
                f"Weekly review: {len(items)} open, {waiting} waiting on them, "
                f"{_count(len(seen.candidates), 'note')} to review"
            )
            if not items and seen.candidates:
                return Draft(f"{title}\n{self.origin}/knowledge")
            total = len(items)
            items = items[: self.rules.weekly_items]
        listed = ""
        if people is not None:
            from .follow_ups import render

            spare = self.room - len(title) - 1 - (ITEM_ROOM if items else 0)
            listed = render(people, self.origin, spare)
        if listed:
            title += "\n" + listed
            if not items:
                return Draft(title)
            title += "\nOpen items:"
        if not items:
            return None
        text, shown = _fit(
            title,
            [_item(item, now, zone, self.origin) for item in items],
            len(items) if total is None else total,
            f"{self.origin}/items",
            self.room,
        )
        return Draft(text, tuple(Ref("item", item.ref) for item in items[:shown]), keys)

    def _candidates(self, seen: Snapshot) -> Draft | None:
        new = [row for row in seen.candidates if str(row.ref) not in seen.told]
        if not new:
            return None
        link = f"{self.origin}/knowledge"
        text, shown = _fit(
            f"{_count(len(new), 'note')} to review: {link}",
            [f"{r.ref}. {plain(r.name, MAX_NAME)}: {plain(r.subject, MAX_SUMMARY)}" for r in new],
            len(new),
            link,
            self.room,
        )
        refs = tuple(Ref("candidate", row.ref) for row in new[:shown])
        return Draft(text, refs, tuple(str(row.ref) for row in new))
