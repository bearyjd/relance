from calendar import month_name
from datetime import UTC, datetime, timedelta, timezone

import pytest

from relance.extraction.schedule import eligible_at, is_urgent, retry_at

NOW = datetime(2026, 2, 3, 10, tzinfo=UTC)


def test_conversation_waits_for_idle_unless_full_or_prioritized() -> None:
    assert eligible_at(count=1, last_event=NOW, priority=False) == NOW + timedelta(minutes=10)
    assert eligible_at(count=29, last_event=NOW, priority=True) == NOW + timedelta(minutes=2)
    assert eligible_at(count=30, last_event=NOW, priority=False) == NOW
    assert eligible_at(count=100, last_event=NOW, priority=True) == NOW
    with pytest.raises(ValueError, match="queued work"):
        eligible_at(count=0, last_event=NOW, priority=False)


def test_retry_uses_an_aware_utc_clock_and_caps_unbounded_failure_counts() -> None:
    local_now = NOW.astimezone(timezone(timedelta(hours=-4)))
    assert retry_at(now=local_now, failures=1) == NOW + timedelta(minutes=1)
    assert retry_at(now=NOW, failures=4) == NOW + timedelta(minutes=8)
    assert retry_at(now=NOW, failures=10**20) == NOW + timedelta(minutes=30)
    with pytest.raises(ValueError, match="aware timestamp"):
        retry_at(now=NOW.replace(tzinfo=None), failures=1)
    with pytest.raises(ValueError, match="failed attempt"):
        retry_at(now=NOW, failures=0)


@pytest.mark.parametrize(
    "text",
    [
        "This is URGENT",
        "Please reply asap",
        "Call me as soon as possible",
        "Could you send the sample map by Friday?",
        "I'll post it before the end of the week",
        "It is due tomorrow",
        "Can you ring by 5pm",
        "Needed by 14:30",
        "Can you ring by 5:30pm",
        "Send it before 11:00am please",
        "It is due 9:15 PM",
        "Could you reply by 5 p.m. today",
        "We have two deadlines",
        "The form is due on 2026-02-05",
        "Could you check it tonight",
        "Could you send the sample map by next week?",
        "The form is due next month",
        "Reply by next  week",
        "Reply by this week",
        "Reply by the next month",
        "Reply by this coming Friday",
        "It has to be ready before the weekend",
        "Please answer by next Monday",
        "Can you do it this Friday?",
        "Can you do it this coming Friday?",
        "Reply by Oct 5",
        "Reply by Oct. 5",
        "Reply before October 5th",
        "The form is due on 5 October",
        "Reply by the 5th of Oct",
        "Reply by the 21st please",
        "The form is due 10/5",
        "The form is due 05/10/2026",
    ],
)
def test_deadline_like_text_is_urgent(text: str) -> None:
    assert is_urgent(text)


@pytest.mark.parametrize("name", month_name[1:])
def test_a_date_in_any_month_is_urgent(name: str) -> None:
    for month in (name, name[:3]):
        assert is_urgent(f"Reply by {month} 5") and is_urgent(f"Reply by 5 {month}")


@pytest.mark.parametrize(
    "text",
    [
        "",
        "Good morning",
        "Could you send the sample map?",
        "The surgent brand is nice",
        "We walked by the river on Friday",
        "How was today",
        "The table was booked by 5 people",
        "We passed it before 10 ambulances came",
        "[voice note]",
        "How was this week",
        "We are paid by the week",
        "See you next week",
        "We go hiking next month",
        "It was finished by week three",
        "We met by October Street",
        "Sales grew by 5 Mayflower boxes",
        "The house was built before May 1920",
        "by" + " " * 50_000,
        "by the " * 10_000,
        "by next" + " " * 50_000,
    ],
)
def test_ordinary_text_is_not_urgent(text: str) -> None:
    assert not is_urgent(text)
