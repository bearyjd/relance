"""Store a parsed WhatsApp export in one enabled conversation.

An export has no message IDs, so messages are matched by author, written time and text.
Copies are counted, which keeps identical repeated lines. Times are stored as written, read as
UTC. Known limits: a renamed participant, an edited message, or a phone that has changed time
zone or platform since the last export no longer matches what is stored, and is added again.
"""

import secrets
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from time import time_ns
from typing import Any
from uuid import UUID

import psycopg
from psycopg.rows import DictRow

from relance.db import audit
from relance.db.fields import FieldProtector

from .whatsapp_export import Export, Message, Platform

MAX_PARTICIPANTS = 2000
# What an export shows in place of a message deleted for everyone.
DELETED = frozenset(
    text + end
    for text in ("This message was deleted", "You deleted this message")
    for end in ("", ".")
)


class ImportRefused(ValueError):
    """The import cannot go ahead. Messages never quote the file."""


class ImportUnavailable(LookupError):
    """The conversation is not an enabled WhatsApp conversation."""


@dataclass(frozen=True)
class Line:
    author: str
    stamp: int
    kind: str
    body: str | None = field(repr=False)  # None where the export shows a deleted message


@dataclass(frozen=True)
class Stored:
    id: UUID
    ordinal: int
    kind: str
    body: str | None = field(repr=False)  # None once erased
    expired: bool = False  # erased here by retention, so the export still shows it


@dataclass(frozen=True)
class Plan:
    new: list[tuple[Line, int]]  # in file order, with the dedupe ordinal
    erase: list[UUID]


def participants(export: Export) -> list[str]:
    return sorted({message.sender for message in export.messages if message.sender is not None})


def _content(platform: Platform, message: Message) -> tuple[str, str | None]:
    """The kind and body to store. File names are dropped: they must not reach a prompt."""
    if message.kind != "media":
        return "text", None if message.body in DELETED else message.body
    caption = message.body.partition("\n")[2]
    if platform == "ios":
        # Any caption comes before the placeholder, behind a mark. A document has its name there.
        head, _, tail = message.body.rpartition("\u200e")
        if tail.endswith(" omitted") or tail.startswith("<attached: "):
            caption = "" if tail == "document omitted" else head
    return "attachment", caption.strip() or "[attachment]"


def plan(lines: list[Line], stored: dict[tuple[str, int], list[Stored]]) -> Plan:
    """Decide what to add and erase. Lines compete only within one author and written time."""
    groups: defaultdict[tuple[str, int], list[int]] = defaultdict(list)
    for index, line in enumerate(lines):
        groups[line.author, line.stamp].append(index)
    chosen: dict[int, int] = {}
    erase: list[UUID] = []
    for key, indexes in groups.items():
        rows = stored.get(key, [])
        live: defaultdict[tuple[str, str], list[UUID]] = defaultdict(list)
        for row in rows:
            if row.body is not None:
                live[row.kind, row.body].append(row.id)
        erased = sum(row.body is None for row in rows)
        expired = [row.id for row in rows if row.expired]
        deleted = [index for index in indexes if lines[index].body is None]
        unmatched = []
        for index in indexes:
            body = lines[index].body
            if body is None:
                continue
            if matches := live[lines[index].kind, body]:
                matches.pop()
            else:
                unmatched.append(index)
        # An expired message the export no longer shows was deleted. Its text is gone, so when there
        # are fewer unknown lines than expired rows, any of those rows can be the deleted one.
        if deleted and len(unmatched) < len(expired):
            erase += expired
        # An export can still hold a message erased here. Its text is gone, so it cannot be told
        # apart from the other unknown lines: none of them is stored.
        if erased > len(deleted) or expired:
            unmatched = []
        if deleted:
            # The export does not say which messages went. Erase all it no longer shows here.
            # One mark can erase several rows, so the rows never tell which marks are new.
            gone = [identifier for matches in live.values() for identifier in matches]
            erase += gone
            erased += len(gone)
        # Every mark keeps at least one erased row. That is what an older export is held against.
        fresh_deletions = deleted[erased:]
        ordinal = max((row.ordinal for row in rows), default=-1)
        for index in sorted([*unmatched, *fresh_deletions]):
            ordinal += 1
            chosen[index] = ordinal
    return Plan([(lines[index], chosen[index]) for index in sorted(chosen)], erase)


def _message_id(started_ms: int, position: int) -> UUID:
    """A version 7 UUID that sorts in file order: messages often share one written minute."""
    return UUID(
        int=(started_ms & (1 << 48) - 1) << 80
        | 7 << 76
        | (position >> 14 & 0xFFF) << 64
        | 2 << 62
        | (position & 0x3FFF) << 48
        | secrets.randbits(48)
    )


def last_import(
    connection: psycopg.Connection[DictRow], conversation: UUID
) -> dict[str, Any] | None:
    return connection.execute(
        # The date order that stored messages have: a run that added none says nothing about it.
        "SELECT added, skipped, run.imported_at AT TIME ZONE 'UTC' AS imported_at, owner_name, "
        "(SELECT adding.date_order FROM ingest.import_runs adding "
        "WHERE adding.conversation_id = %s AND adding.added > 0 "
        "ORDER BY adding.imported_at DESC, adding.id LIMIT 1) AS date_order "
        "FROM ingest.import_runs run WHERE conversation_id = %s "
        "ORDER BY run.imported_at DESC, id LIMIT 1",
        (conversation, conversation),
    ).fetchone()


def _check_owner(
    connection: psycopg.Connection[DictRow], conversation: UUID, owner: str | None, names: list[str]
) -> None:
    earlier = connection.execute(
        "SELECT DISTINCT owner_name FROM ingest.import_runs "
        "WHERE conversation_id = %s AND owner_name IS NOT NULL",
        (conversation,),
    ).fetchall()
    if any(row["owner_name"] != owner and row["owner_name"] in names for row in earlier):
        raise ImportRefused("An earlier import here used another participant as you.")


def import_export(
    connection: psycopg.Connection[DictRow],
    protector: FieldProtector,
    conversation: UUID,
    export: Export,
    *,
    digest: str,
    owner: str | None,
) -> None:
    """Add what is new, in the caller's transaction. `owner` is the participant who is you."""
    # Held to commit, like every other ingest mutation: consent cannot be withdrawn halfway.
    if (
        connection.execute(
            "SELECT 1 FROM ingest.conversations "
            # A bridged room is filled by the adapter: an export would store it all twice.
            "WHERE id = %s AND channel = 'whatsapp' AND enabled "
            "AND NOT starts_with(external_id, '!') FOR UPDATE",
            (conversation,),
        ).fetchone()
        is None
    ):
        raise ImportUnavailable
    names = participants(export)
    if owner is not None and owner not in names:
        raise ImportRefused("Choose one of the participants in the file.")
    if len(names) > MAX_PARTICIPANTS:
        raise ImportRefused("The file has too many participants.")
    if any(
        message.sent_at.replace(tzinfo=UTC) > datetime.now(UTC) + timedelta(days=1)
        for message in export.messages
    ):
        raise ImportRefused("The file has dates in the future. Check the date order.")
    _check_owner(connection, conversation, owner, names)

    lines: list[Line] = []
    same_file = connection.execute(
        "SELECT owner_name, date_order FROM ingest.import_runs "
        "WHERE conversation_id = %s AND file_sha256 = %s LIMIT 1",
        (conversation, digest),
    ).fetchone()
    # Nothing is read again, so other answers would be recorded but not true of what is stored.
    if same_file is not None and (
        same_file["owner_name"] != owner or same_file["date_order"] != export.date_order
    ):
        raise ImportRefused("This file was already imported here with other answers.")
    if same_file is None:
        senders = {
            row["label"]: str(row["identity_id"])
            for row in connection.execute(
                "SELECT label, identity_id FROM ingest.web_import_senders(%s, %s, %s::text[])",
                (conversation, owner, [name for name in names if name != owner]),
            ).fetchall()
        }
        if owner in senders:
            raise ImportRefused("An earlier import here used that participant as someone else.")
        for message in export.messages:
            if message.sender is None:
                continue
            kind, body = _content(export.platform, message)
            if body == "":
                continue
            author = "me" if message.sender == owner else senders[message.sender]
            stamp = int(message.sent_at.replace(tzinfo=UTC).timestamp()) * 1000
            lines.append(Line(author, stamp, kind, body))

    decided = plan(lines, _stored(connection, protector, conversation, lines))
    started = time_ns() // 1_000_000
    ids = [_message_id(started, position) for position in range(len(decided.new))]
    bodies = [
        None if line.body is None else protector.protect("message", identifier, line.body)
        for identifier, (line, _) in zip(ids, decided.new, strict=True)
    ]
    added = sum(body is not None for body in bodies)
    skipped = len(export.messages) - added
    connection.execute(
        "SELECT ingest.web_import_messages(%s, %s, %s, %s, %s, %s::uuid[], %s::uuid[], "
        "%s::bigint[], %s::integer[], %s::text[], %b::bytea[], %s, %s::uuid[])",
        (
            conversation,
            digest,
            owner,
            export.date_order,
            skipped,
            ids,
            [None if line.author == "me" else UUID(line.author) for line, _ in decided.new],
            [line.stamp for line, _ in decided.new],
            [ordinal for _, ordinal in decided.new],
            [line.kind for line, _ in decided.new],
            bodies,
            protector.key_version,
            decided.erase,
        ),
    )
    audit.append(
        connection,
        "conversation.imported",
        conversation,
        added=added,
        skipped=skipped,
        erased=len(decided.erase),
    )


def _stored(
    connection: psycopg.Connection[DictRow],
    protector: FieldProtector,
    conversation: UUID,
    lines: list[Line],
) -> dict[tuple[str, int], list[Stored]]:
    stored: defaultdict[tuple[str, int], list[Stored]] = defaultdict(list)
    if not lines:
        return stored
    rows = connection.execute(
        "SELECT id, author_key, sent_ts_ms, dedupe_ordinal, kind, body_enc, key_version, "
        "erased_reason "
        "FROM ingest.messages WHERE conversation_id = %s AND sent_ts_ms BETWEEN %s AND %s",
        (conversation, min(line.stamp for line in lines), max(line.stamp for line in lines)),
    )
    for row in rows:
        body = (
            None
            if row["body_enc"] is None
            else protector.reveal(
                "message", row["id"], row["body_enc"], key_version=row["key_version"]
            )
        )
        stored[row["author_key"], row["sent_ts_ms"]].append(
            Stored(
                row["id"],
                row["dedupe_ordinal"],
                row["kind"],
                body,
                expired=row["erased_reason"] == "retention",
            )
        )
    return stored
