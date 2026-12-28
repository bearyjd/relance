"""Timing rules for one conversation's extraction work."""

import os
import re
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

# The owner's time zone: days, quiet hours, the digest and words like "tomorrow" follow it. UTC
# unless set. An unknown name stops the service at its start.
TIMEZONE = os.environ.get("RELANCE_TIMEZONE") or "UTC"
ZONE = ZoneInfo(TIMEZONE)
MAX_BATCH = 30
NORMAL_IDLE = timedelta(minutes=10)
PRIORITY_IDLE = timedelta(minutes=2)
INITIAL_RETRY = timedelta(minutes=1)
MAX_RETRY = timedelta(minutes=30)
# A wrong match costs one earlier pass, so these stay simple. English only, like the simulator.
_DAY = r"(?:mon|tues|wednes|thurs|fri|satur|sun)day"
_MONTH = (
    r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?"
    r"|sept?(?:ember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
)
_NTH = r"\d{1,2}(?:st|nd|rd|th)"
# "Oct 5", "October 5th", "5 October", "5th of Oct", "the 5th", "10/5" and "2026-10-05".
_DATE = (
    rf"(?:{_MONTH}\.?\s+(?:{_NTH}|\d{{1,2}})|(?:{_NTH}|\d{{1,2}})\s+(?:of\s+)?{_MONTH}|{_NTH}"
    r"|\d{1,2}/\d{1,2}(?:/\d{2,4})?|\d{4}-\d\d-\d\d)"
)
_TIME = r"\d{1,2}(?:(?::\d\d)?\s?[ap]\.?m|:\d\d)"
URGENT = re.compile(
    r"\b(?:urgent(?:ly)?|asap|as soon as possible|emergency|deadlines?|right away|immediately"
    rf"|tonight|this\s+(?:coming\s+)?{_DAY}"
    r"|(?:by|before|until|due)\s+(?:(?:the\s+)?(?:this|next|coming)\s+(?:week|month)"
    r"|(?:(?:on|the|this|next|coming)\s+){0,2}"
    rf"(?:today|tomorrow|noon|midnight|eod|cob|end\s+of|{_DAY}|{_DATE}|{_TIME}"
    r"|weekend)))\b",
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
