"""The owner's record of security-relevant actions: IDs, counts and flags, never content."""

from typing import Any
from uuid import UUID

import psycopg
from psycopg.rows import DictRow
from psycopg.types.json import Jsonb

SHOWN = 100
LABELS = {
    "login.succeeded": "Signed in",
    "login.failed": "Sign-in failed",
    "conversation.enabled": "Conversation enabled",
    "conversation.disabled": "Conversation disabled",
    "conversation.knowledge_set": "Knowledge setting saved",
    "settings.new_chats": "Switching on new chats changed",
    "conversation.imported": "Export imported",
    "conversation.purge_requested": "Conversation purge requested",
    "contact.merged": "Contact merged",
    "contact.merge_undone": "Contact merge undone",
    "contact.vip_set": "VIP setting saved",
    "contact.purge_requested": "Contact purge requested",
}


def append(
    connection: psycopg.Connection[Any],
    action: str,
    object_id: UUID | None = None,
    **counts: int,
) -> None:
    """Add one entry in the transaction of the action it records, so both commit or neither.

    The database refuses an unknown action, and any detail but the counts or flags of that action.
    """
    connection.execute("SELECT core.append_audit(%s, %s, %s)", (action, object_id, Jsonb(counts)))


def page(connection: psycopg.Connection[DictRow], before: int | None) -> tuple[list[DictRow], bool]:
    """Return the newest entries, or those before an entry, and whether older ones remain."""
    rows = connection.execute(
        "SELECT id, at AT TIME ZONE 'UTC' AS at, action, object_type, object_id, detail "
        "FROM core.audit_log WHERE %(before)s::bigint IS NULL OR id < %(before)s "
        "ORDER BY id DESC LIMIT %(limit)s",
        {"before": before, "limit": SHOWN + 1},
    ).fetchall()
    for row in rows:
        verb = row["action"].removeprefix("command.")
        row["label"] = LABELS.get(row["action"], f"Command: {verb}")
    return rows[:SHOWN], len(rows) > SHOWN
