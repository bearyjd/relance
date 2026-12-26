"""Timing rules for one conversation's extraction work."""

import re
from datetime import UTC, datetime, timedelta

TIMEZONE = "UTC"  # The owner's choice, recorded in docs/DECISIONS.md.
MAX_BATCH = 30
NORMAL_IDLE = timedelta(minutes=10)
PRIORITY_IDLE = timedelta(minutes=2)
INITIAL_RETRY = timedelta(minutes=1)
MAX_RETRY = timedelta(minutes=30)
# A wrong match costs one earlier pass, so these stay simple. English only, like the simulator.
URGENT = re.compile(
    r"\b(?:urgent(?:ly)?|asap|as soon as possible|emergency|deadlines?|right away|immediately"
    r"|tonight|(?:by|before|until|due)\s+(?:on\s+|the\s+)?(?:today|tomorrow|noon|midnight|eod|cob"
    r"|end\s+of|(?:mon|tues|wednes|thurs|fri|satur|sun)day"
    r"|\d{1,2}(?:(?::\d\d)?\s?[ap]\.?m|:\d\d)|\d{4}-\d\d-\d\d))\b",
    re.IGNORECASE,
)


def is_urgent(text: str) -> bool:
    """Tell whether a message sounds urgent or names a deadline, by fixed phrases only."""
    return URGENT.search(text) is not None


def eligible_at(*, count: int, last_event: datetime, priority: bool) -> datetime:
    """Return the earliest run time for ready work in one conversation."""
    if type(count) is not int or count < 1 or last_event.utcoffset() is None:
        raise ValueError("Extraction needs queued work and an aware timestamp")
    last_event = last_event.astimezone(UTC)
    if count >= MAX_BATCH:
        return last_event
    return last_event + (PRIORITY_IDLE if priority else NORMAL_IDLE)


def retry_at(*, now: datetime, failures: int) -> datetime:
    """Return the next availability after a transient provider failure."""
    if type(failures) is not int or failures < 1 or now.utcoffset() is None:
        raise ValueError("A retry needs a failed attempt and an aware timestamp")
    delay = min(MAX_RETRY, INITIAL_RETRY * (1 << min(failures - 1, 5)))
    return now.astimezone(UTC) + delay
