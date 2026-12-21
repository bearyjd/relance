"""Compute the CRM Today ordering score from trusted local fields."""

from datetime import UTC, date, datetime, timedelta


def urgency(today: date, due: date | None) -> float:
    if due is None:
        return 0.0
    days = (due - today).days
    if days < 0:
        return 1.0
    if days == 0:
        return 0.8
    if days <= 3:
        return 0.5
    return 0.2


def score(
    *,
    now: datetime,
    owner_today: date,
    created_at: datetime,
    due: date | None,
    vip: bool,
    confidence: float,
) -> float:
    if now.utcoffset() is None or created_at.utcoffset() is None or not 0 <= confidence <= 1:
        raise ValueError("Invalid item timestamps or confidence")
    elapsed = now.astimezone(UTC) - created_at.astimezone(UTC)
    age = max(0.0, min(elapsed / timedelta(days=14), 1.0))
    return 40 * urgency(owner_today, due) + 30 * vip + 20 * age + 10 * confidence
