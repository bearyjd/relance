"""A sliding window over the times kept in one database row."""

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta


def utc_now() -> datetime:
    return datetime.now(UTC)


def admit(
    times: Sequence[datetime], now: datetime, *, limit: int, window: timedelta
) -> tuple[list[datetime], bool]:
    """Return the times to store and whether one more was admitted at `now`.

    A refusal adds nothing, so a full window always drains. A time ahead of `now` means the
    clock went back: it counts from `now`, and storing that keeps the wait to one window.
    """
    kept = [min(at, now) for at in times if min(at, now) > now - window]
    if len(kept) >= limit:
        return kept, False
    return [*kept, now], True
