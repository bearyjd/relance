"""Generate a deterministic fictional WhatsApp export and the messages it encodes.

The layout follows commonly seen variants and is UNVERIFIED against a real export.
It deliberately shares no code with the parser, so the two can disagree.
"""

import argparse
import random
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta

SEED = 20261220
SENDERS = ("Example Owner", "Example Organizer", "Sample Neighbour", "Zoë Fictional 🌻")
CHAT = "Example Rehearsal Group"
TEXTS = (
    "Could you bring the rehearsal notes?",
    "I'll send the sample checklist tonight.",
    "Time: 10:30 - by the side door.",
    "Thanks 👨‍👩‍👧 see you there",
    "שלום \u200fpractice",
    "12/12 is the date we pencilled in [draft]",
)
CONTINUATIONS = ("Use the copy in the practice folder.", "", "- second point: the mock map")
NOTICE = "Messages and calls are end-to-end encrypted."


@dataclass(frozen=True)
class Variant:
    platform: str = "ios"  # or "android"
    day_first: bool = True
    twelve_hour: bool = False
    separator: str = "/"
    long_year: bool = True
    marks: bool = True  # direction marks, narrow spaces and CRLF, as some phones write


@dataclass(frozen=True)
class Truth:
    sent_at: datetime
    sender: str | None
    body: str
    kind: str


def messages(
    rng: random.Random, variant: Variant, count: int, *, ambiguous: bool = False
) -> list[Truth]:
    """Chronological ground truth. `ambiguous` keeps every day of the month at 12 or less."""
    ios = variant.platform == "ios"
    when = datetime(2026, 1, 2, 0, 0)
    out = [Truth(when, None, NOTICE, "system")]
    for index in range(1, count):
        when += timedelta(minutes=rng.randrange(1, 600), seconds=rng.randrange(60) if ios else 0)
        if ambiguous and when.day > 12:
            when = when.replace(year=when.year + when.month // 12, month=when.month % 12 + 1, day=1)
        elif not ambiguous and index == count // 2:
            when = when.replace(day=20) if when.day < 20 else when + timedelta(days=1)
        sender: str | None = rng.choice(SENDERS)
        kind = rng.choice(("text", "text", "text", "multi", "media", "system"))
        if kind == "system":
            body = f"{rng.choice(SENDERS)} added {rng.choice(SENDERS)}"
            sender = None
        elif kind == "media":
            if ios:
                body = rng.choice(
                    ("image omitted", "sticker omitted", "<attached: 00000001-PHOTO-sample.jpg>")
                )
            else:
                body = rng.choice(("<Media omitted>", "IMG-sample.jpg (file attached)"))
                if body.endswith("(file attached)"):
                    body += "\nThe caption for the sample photo"
        else:
            body = rng.choice(TEXTS)
            if kind == "multi":
                body = "\n".join([body, rng.choice(CONTINUATIONS), rng.choice(TEXTS)])
            kind = "text"
        out.append(Truth(when, sender, body, kind))
    return out


def stamp(when: datetime, variant: Variant) -> str:
    sep = variant.separator
    year = f"{when.year}" if variant.long_year else f"{when.year % 100:02}"
    first, second = (when.day, when.month) if variant.day_first else (when.month, when.day)
    day = (
        f"{first:02}{sep}{second:02}{sep}{year}"
        if variant.day_first
        else f"{first}{sep}{second}{sep}{year}"
    )
    seconds = f":{when.second:02}" if variant.platform == "ios" else ""
    if variant.twelve_hour:
        space = "\u202f" if variant.marks else " "
        half = "AM" if when.hour < 12 else "PM"
        clock = f"{when.hour % 12 or 12}:{when.minute:02}{seconds}{space}{half}"
    else:
        clock = f"{when.hour:02}:{when.minute:02}{seconds}"
    return f"{day}, {clock}"


def render(truth: list[Truth], variant: Variant) -> bytes:
    mark = "\u200e" if variant.marks else ""
    lines = []
    for message in truth:
        body = message.body
        if variant.platform == "ios":
            prefix = f"[{stamp(message.sent_at, variant)}] "
            if message.sender is None:
                # iOS files notices under the chat name, told apart by the mark.
                prefix += f"{CHAT}: {mark}" if mark else ""
            else:
                prefix += f"{message.sender}: "
                if message.kind == "media":
                    prefix += mark
            line = (mark if message.kind != "text" else "") + prefix + body
        else:
            prefix = f"{stamp(message.sent_at, variant)} - "
            if message.sender is not None:
                name = message.sender
                prefix += f"\u202a{name}\u202c: " if variant.marks else f"{name}: "
            line = prefix + body
        lines.append(line)
    newline = "\r\n" if variant.marks else "\n"
    text = "\n".join(lines) + "\n"
    return (("\ufeff" if variant.marks else "") + text.replace("\n", newline)).encode()


def generate(
    seed: int, variant: Variant, count: int = 60, *, ambiguous: bool = False
) -> tuple[bytes, list[Truth]]:
    rng = random.Random(seed)  # noqa: S311 - deterministic fictional fixtures
    truth = messages(rng, variant, count, ambiguous=ambiguous)
    return render(truth, variant), truth


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed", type=int, default=SEED)
    parser.add_argument("--count", type=int, default=60)
    parser.add_argument("--platform", choices=("ios", "android"), default="ios")
    parser.add_argument("--month-first", action="store_true")
    parser.add_argument("--twelve-hour", action="store_true")
    parser.add_argument("--ambiguous", action="store_true")
    args = parser.parse_args()
    variant = Variant(args.platform, not args.month_first, args.twelve_hour)
    data, _ = generate(args.seed, variant, args.count, ambiguous=args.ambiguous)
    sys.stdout.buffer.write(data)


if __name__ == "__main__":
    main()
