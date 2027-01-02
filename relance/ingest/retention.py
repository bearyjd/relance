"""Erase message bodies the owner no longer wants kept, and drafts nobody may see any more."""

import os
import re
from datetime import datetime

import psycopg

from relance.db.limits import LIMITS

DEFAULT_DAYS = 90
MAX_DAYS = 3650


def retention_days() -> int:
    """Read the setting. A value that is not a plain number of days stops the service."""
    value = os.environ.get("RELANCE_RETENTION_DAYS", str(DEFAULT_DAYS))
    if not re.fullmatch(r"[1-9][0-9]{0,3}", value) or int(value) > MAX_DAYS:
        raise ValueError(f"RELANCE_RETENTION_DAYS must be a whole number from 1 to {MAX_DAYS}")
    return int(value)


def expire_bodies(url: str, *, days: int, now: datetime, limit: int = 100) -> int:
    """Erase up to `limit` bodies stored at least `days` ago, and return how many.

    Each conversation commits on its own, so a crash loses only the batch in progress and no
    conversation stays locked for the whole run.
    """
    if now.utcoffset() is None:
        raise ValueError("Retention needs an aware time")
    erased = 0
    with psycopg.connect(url, autocommit=True, **LIMITS) as connection:
        while erased < limit:
            row = connection.execute(
                "SELECT ingest.expire_bodies(%s, %s, %s)", (now, days, limit - erased)
            ).fetchone()
            if row is None or row[0] == 0:
                break
            erased += int(row[0])
    return erased


def record_writing(url: str, writes: bool) -> None:
    """Record whether this worker writes suggestions, for the services that queue them."""
    with psycopg.connect(url, **LIMITS) as connection:
        connection.execute("SELECT core.record_model_switch(%s)", (writes,))


def prune_drafts(url: str) -> int:
    """Erase drafts that were not sent and no longer may be, and return how many rows changed."""
    with psycopg.connect(url, **LIMITS) as connection:
        row = connection.execute("SELECT relay.prune_drafts()").fetchone()
    return 0 if row is None else int(row[0])
