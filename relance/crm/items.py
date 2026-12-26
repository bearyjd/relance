"""Relance item lifecycle and transactional event writes."""

import hashlib
import json
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Literal
from uuid import UUID

import psycopg
from psycopg.rows import DictRow, dict_row

from relance.db.limits import LIMITS

Status = Literal["open", "snoozed", "done", "dismissed"]
Actor = Literal["user", "pipeline", "system"]
Resolution = Literal["user", "auto", "withdrawn", "aged_out"]
DismissReason = Literal["not_a_task", "wrong"]


class Action(StrEnum):
    SNOOZE = "snooze"
    UNSNOOZE = "unsnooze"
    WAKE = "wake"
    DONE = "done"
    AUTO_DONE = "auto_done"
    WITHDRAWN = "withdrawn"
    AGED_OUT = "aged_out"
    NOT_A_TASK = "not_a_task"
    WRONG = "wrong"
    REOPEN = "reopen"
    UNDO = "undo"


class InvalidTransition(ValueError):
    """The action is unavailable for this item in its current state."""


class ItemNotFound(LookupError):
    """No item matches the scoped reference."""


@dataclass(frozen=True)
class ItemState:
    status: Status
    kind: str
    created_at: datetime
    snoozed_until: datetime | None = None
    resolution: Resolution | None = None
    dismiss_reason: DismissReason | None = None
    closed_at: datetime | None = None


@dataclass(frozen=True)
class Rule:
    allowed: frozenset[Status]
    target: Status
    actor: Actor
    resolution: Resolution | None = None
    dismiss_reason: DismissReason | None = None


OPEN: frozenset[Status] = frozenset({"open"})
SNOOZED: frozenset[Status] = frozenset({"snoozed"})
ACTIVE = OPEN | SNOOZED
RULES = {
    Action.SNOOZE: Rule(OPEN, "snoozed", "user"),
    Action.UNSNOOZE: Rule(SNOOZED, "open", "user"),
    Action.WAKE: Rule(SNOOZED, "open", "system"),
    Action.DONE: Rule(ACTIVE, "done", "user", resolution="user"),
    Action.AUTO_DONE: Rule(ACTIVE, "done", "pipeline", resolution="auto"),
    Action.WITHDRAWN: Rule(ACTIVE, "done", "pipeline", resolution="withdrawn"),
    Action.AGED_OUT: Rule(OPEN, "done", "system", resolution="aged_out"),
    Action.NOT_A_TASK: Rule(ACTIVE, "dismissed", "user", dismiss_reason="not_a_task"),
    Action.WRONG: Rule(ACTIVE, "dismissed", "user", dismiss_reason="wrong"),
    Action.REOPEN: Rule(frozenset({"done"}), "open", "user"),
    Action.UNDO: Rule(frozenset({"done", "dismissed"}), "open", "user"),
}

FYI_LIFETIME = timedelta(days=7)
# Owner snoozes win over ageing, and an item that was reopened, woken or otherwise changed gets
# another full period. Rows held by an owner action are skipped and picked up on a later run.
DUE = {
    Action.WAKE: """
        SELECT id, status, kind, created_at, snoozed_until, resolution, dismiss_reason, closed_at
          FROM crm.items
         WHERE status = 'snoozed' AND snoozed_until <= %s
         ORDER BY snoozed_until, id LIMIT %s FOR UPDATE SKIP LOCKED
    """,
    Action.AGED_OUT: """
        SELECT id, status, kind, created_at, snoozed_until, resolution, dismiss_reason, closed_at
          FROM crm.items
         WHERE status = 'open' AND kind = 'fyi' AND GREATEST(created_at, updated_at) <= %s
         ORDER BY updated_at, id LIMIT %s FOR UPDATE SKIP LOCKED
    """,
}


def rule_for(action: Action) -> Rule:
    if not isinstance(action, Action):
        raise InvalidTransition("Unknown item action")
    return RULES[action]


def plan_transition(
    state: ItemState, action: Action, now: datetime, *, until: datetime | None = None
) -> ItemState:
    if now.utcoffset() is None or (until is not None and until.utcoffset() is None):
        raise InvalidTransition("Item actions require timezone-aware timestamps")
    rule = rule_for(action)
    if state.status not in rule.allowed:
        raise InvalidTransition("Item action is unavailable in its current state")
    if action == Action.SNOOZE:
        if until is None or until <= now:
            raise InvalidTransition("Snoozing requires a future time")
    elif until is not None:
        raise InvalidTransition("Only snoozing takes an end time")
    if action == Action.WAKE and (state.snoozed_until is None or now < state.snoozed_until):
        raise InvalidTransition("The snooze window has not elapsed")
    # In UTC, because Python adds days to the wall clock of the zone the database session uses.
    if action == Action.AGED_OUT and (
        state.kind != "fyi" or now < state.created_at.astimezone(UTC) + FYI_LIFETIME
    ):
        raise InvalidTransition("Only an FYI at least seven days old can age out")
    return ItemState(
        status=rule.target,
        kind=state.kind,
        created_at=state.created_at,
        snoozed_until=until,
        resolution=rule.resolution,
        dismiss_reason=rule.dismiss_reason,
        closed_at=now if rule.target in {"done", "dismissed"} else None,
    )


def source_revisions(connection: psycopg.Connection[DictRow], ids: list[UUID]) -> dict[UUID, str]:
    rows = connection.execute(
        """
        SELECT item.id AS item_id, link.message_id, message.id AS visible_id, message.edited_at,
               message.quote_author_key, message.quote_ts_ms, message.erased_reason,
               message.body_enc IS NOT NULL AS has_body
          FROM crm.items item
          LEFT JOIN crm.item_source_privacy link ON link.item_id = item.id
          LEFT JOIN ingest.messages message ON message.id = link.message_id
           AND message.conversation_id = item.conversation_id
         WHERE item.id = ANY(%s)
         ORDER BY item.id, link.message_id
        """,
        (ids,),
    ).fetchall()
    grouped: dict[UUID, list[dict[str, object]]] = {}
    for row in rows:
        grouped.setdefault(row.pop("item_id"), []).append(row)
    return {
        item: hashlib.sha256(json.dumps(records, default=str, sort_keys=True).encode()).hexdigest()
        for item, records in grouped.items()
    }


def record_transition(
    connection: psycopg.Connection[DictRow],
    item: UUID,
    state: ItemState,
    action: Action,
    *,
    until: datetime | None = None,
    now: datetime | None = None,
) -> ItemState:
    """Write a permitted transition and its event while the caller holds the item row lock."""
    # Take the clock after acquiring the lock so a delayed action cannot backdate the event.
    now = now or datetime.now(UTC)
    updated = plan_transition(state, action, now, until=until)
    connection.execute(
        "UPDATE crm.items SET status = %s, snoozed_until = %s, resolution = %s, "
        "dismiss_reason = %s, closed_at = %s, "
        "updated_at = GREATEST(%s, updated_at + interval '1 microsecond') WHERE id = %s",
        (
            updated.status,
            updated.snoozed_until,
            updated.resolution,
            updated.dismiss_reason,
            updated.closed_at,
            now,
            item,
        ),
    )
    connection.execute(
        "INSERT INTO crm.item_events (item_id, actor, event, from_status, to_status, at) "
        "VALUES (%s, %s, %s, %s, %s, %s)",
        (item, rule_for(action).actor, action.value, state.status, updated.status, now),
    )
    return updated


def _lock_reviewed(
    connection: psycopg.Connection[DictRow],
    conversation: UUID,
    ref: int,
    *,
    enabled_only: bool,
    expected_updated_at: datetime | None,
    expected_sources: str | None,
) -> DictRow:
    """Lock an item for an owner decision, or refuse if it changed since the owner saw it."""
    if expected_sources is not None:
        isolation = connection.execute("SHOW transaction_isolation").fetchone()
        if isolation is None or isolation["transaction_isolation"] != "read committed":
            raise InvalidTransition("Item review requires read committed isolation")
    if enabled_only:
        enabled = connection.execute(
            "SELECT 1 FROM ingest.conversations WHERE id = %s AND enabled FOR SHARE",
            (conversation,),
        ).fetchone()
        if enabled is None:
            raise ItemNotFound("No item matches this conversation and reference")
    row = connection.execute(
        "SELECT id, status, kind, created_at, snoozed_until, resolution, dismiss_reason, "
        "closed_at, updated_at, maybe_done FROM crm.items "
        "WHERE conversation_id = %s AND ref = %s FOR UPDATE",
        (conversation, ref),
    ).fetchone()
    if row is None:
        raise ItemNotFound("No item matches this conversation and reference")
    revision = row.pop("updated_at")
    if expected_updated_at is not None and revision != expected_updated_at:
        raise InvalidTransition("The item changed since its review")
    if (
        expected_sources is not None
        and source_revisions(connection, [row["id"]]).get(row["id"]) != expected_sources
    ):
        raise InvalidTransition("The item sources changed since its review")
    return row


class ItemStore:
    def __init__(self, url: str) -> None:
        self._url = url

    def apply_owner_action(
        self,
        conversation: UUID,
        ref: int,
        action: Action,
        *,
        until: datetime | None = None,
        transaction: psycopg.Connection[DictRow] | None = None,
        expected_updated_at: datetime | None = None,
        expected_sources: str | None = None,
    ) -> ItemState:
        rule = rule_for(action)
        if rule.actor != "user":
            raise InvalidTransition("An owner action must come from the owner action set")
        context = (
            nullcontext(transaction)
            if transaction is not None
            else psycopg.connect(self._url, row_factory=dict_row, **LIMITS)
        )
        with context as connection:
            row = _lock_reviewed(
                connection,
                conversation,
                ref,
                enabled_only=transaction is not None,
                expected_updated_at=expected_updated_at,
                expected_sources=expected_sources,
            )
            item = row.pop("id")
            del row["maybe_done"]
            return record_transition(connection, item, ItemState(**row), action, until=until)

    def keep_open(
        self,
        conversation: UUID,
        ref: int,
        *,
        transaction: psycopg.Connection[DictRow],
        expected_updated_at: datetime,
        expected_sources: str,
    ) -> None:
        """Clear "maybe done" because the owner says the item still stands. Its state stays."""
        row = _lock_reviewed(
            transaction,
            conversation,
            ref,
            enabled_only=True,
            expected_updated_at=expected_updated_at,
            expected_sources=expected_sources,
        )
        if not row["maybe_done"] or row["status"] not in ACTIVE:
            raise InvalidTransition("Only an active item marked maybe done can be kept open")
        now = datetime.now(UTC)
        transaction.execute(
            "UPDATE crm.items SET maybe_done = false, "
            "updated_at = GREATEST(%s, updated_at + interval '1 microsecond') WHERE id = %s",
            (now, row["id"]),
        )
        transaction.execute(
            "INSERT INTO crm.item_events (item_id, actor, event, from_status, to_status, at) "
            "VALUES (%s, 'user', 'still_open', %s, %s, %s)",
            (row["id"], row["status"], row["status"], now),
        )

    def apply_due(self, action: Action, *, now: datetime, limit: int = 100) -> int:
        """Apply one time-based system transition to a batch of items that have reached it."""
        if action not in DUE:
            raise InvalidTransition("Only waking and ageing out run on a schedule")
        if now.utcoffset() is None or type(limit) is not int or not 1 <= limit <= 500:
            raise ValueError("Scheduled transitions need an aware time and a bounded batch")
        cutoff = now.astimezone(UTC) - FYI_LIFETIME if action == Action.AGED_OUT else now
        with psycopg.connect(self._url, row_factory=dict_row, **LIMITS) as connection:
            rows = connection.execute(DUE[action], (cutoff, limit)).fetchall()
            for row in rows:
                item = row.pop("id")
                state = ItemState(**row)
                record_transition(connection, item, state, action, now=now)
            return len(rows)
