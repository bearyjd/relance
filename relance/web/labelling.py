"""Owner labelling of stored conversation segments into the private evaluation set.

The labelled file copies message text out of the database, so every access re-checks
those copies against their sources and drops segments whose text was deleted or changed.
"""

import hashlib
import json
import re
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, date
from typing import Any
from uuid import UUID

import psycopg
from psycopg import sql
from psycopg.rows import DictRow, dict_row
from pydantic import TypeAdapter

from relance.db.fields import FieldProtector, InvalidProtectedField
from relance.extraction.evaluation import KINDS, Segment

from .label_file import MAX_BYTES, LabelDirectory, LabelFile, LabelFileError, Line, Record

MAX_SEGMENT = 30
OFFERED = 200
ITEM_ROWS = 10
KNOWLEDGE_ROWS = 5
OPEN_ROWS = 5
KNOWLEDGE_KINDS = ("person_fact", "decision", "recommendation", "link", "reference")
OUTCOMES = ("done", "withdrawn")
FIELDS = frozenset(
    {"digest", "tags"}
    | {f"item_{row}_{name}" for row in range(ITEM_ROWS) for name in ("kind", "who", "src", "due")}
    | {f"note_{row}_{name}" for row in range(KNOWLEDGE_ROWS) for name in ("kind", "src")}
    | {
        f"open_{row}_{name}"
        for row in range(OPEN_ROWS)
        for name in ("kind", "who", "summary", "outcome", "src")
    }
)
SEGMENT = TypeAdapter(Segment)
# Erased, retention-cleared and remotely deleted rows are never offered.
READABLE = sql.SQL("body_enc IS NOT NULL AND erased_at IS NULL")
MESSAGE = sql.SQL(
    "id, from_me, author_key, sent_ts_ms, sent_at, body_enc, key_version, "
    "quote_author_key, quote_ts_ms, mentions_me"
)
Connection = psycopg.Connection[DictRow]


class LabelUnavailable(LookupError):
    """The conversation or segment is absent, disabled or erased."""


class SegmentChanged(RuntimeError):
    """The messages changed after the owner was shown them."""


class InvalidLabel(ValueError):
    """A submitted label is incomplete or cites something outside the segment."""


@dataclass(frozen=True)
class View:
    conversation: DictRow
    messages: list[dict[str, Any]] = field(repr=False)
    participants: list[str]
    start: UUID
    end: UUID

    @property
    def record_id(self) -> str:
        key = f"{self.conversation['id']}:{self.start}:{self.end}"
        return "seg-" + hashlib.sha256(key.encode()).hexdigest()[:24]

    @property
    def digest(self) -> str:
        shown = [self.conversation["knowledge_enabled"], self.wire()]
        return hashlib.sha256(json.dumps(shown).encode()).hexdigest()

    def wire(self) -> list[dict[str, object]]:
        """Messages in the eval format: aliases only, no names, numbers or database IDs."""
        return [
            {key: value for key, value in row.items() if key not in ("id", "sent_at")}
            for row in self.messages
        ]


def _cited(text: str, mids: set[str]) -> list[str]:
    sources = re.split(r"[\s,]+", text.strip())
    if not sources[0] or len(set(sources)) != len(sources) or not mids.issuperset(sources):
        raise InvalidLabel("Cite message IDs from this segment, each once, such as m1 m2")
    return sources


def _blank(values: Mapping[str, str], *names: str) -> None:
    if any(values[name].strip() for name in names):
        raise InvalidLabel("A row has details but no kind")


def _choice(value: str, allowed: list[str] | tuple[str, ...]) -> str:
    if value not in allowed:
        raise InvalidLabel("Choose one of the listed values")
    return value


def build_record(view: View, values: Mapping[str, str]) -> Record:
    """Turn one submitted form into a line of the eval set, or refuse it whole."""
    mids = {str(row["mid"]) for row in view.messages}
    others = [party for party in view.participants if party != "me"]
    knowledge_enabled = bool(view.conversation["knowledge_enabled"])
    items: list[Record] = []
    knowledge: list[Record] = []
    open_items: list[Record] = []
    resolutions: list[Record] = []
    for row in range(ITEM_ROWS):
        prefix = f"item_{row}_"
        if not values[prefix + "kind"]:
            # "who" is a select and always holds a value, so it is not evidence of a label.
            _blank(values, prefix + "src", prefix + "due")
            continue
        item: Record = {
            "kind": _choice(values[prefix + "kind"], KINDS),
            "who": _choice(values[prefix + "who"], others),
            "sources": _cited(values[prefix + "src"], mids),
        }
        if due := values[prefix + "due"].strip():
            try:
                if date.fromisoformat(due).isoformat() != due:
                    raise ValueError
            except ValueError:
                raise InvalidLabel("A due date must look like 2026-03-06") from None
            item["due"] = due
        items.append(item)
    for row in range(KNOWLEDGE_ROWS):
        prefix = f"note_{row}_"
        if not values[prefix + "kind"]:
            _blank(values, prefix + "src")
            continue
        if not knowledge_enabled:
            raise InvalidLabel("Knowledge is turned off for this conversation")
        knowledge.append(
            {
                "kind": _choice(values[prefix + "kind"], KNOWLEDGE_KINDS),
                "sources": _cited(values[prefix + "src"], mids),
            }
        )
    for row in range(OPEN_ROWS):
        prefix = f"open_{row}_"
        if not values[prefix + "kind"]:
            _blank(values, prefix + "summary", prefix + "outcome", prefix + "src")
            continue
        summary = values[prefix + "summary"].strip()
        if not 1 <= len(summary) <= 160:
            raise InvalidLabel("An open item needs a summary of 1 to 160 characters")
        ref = len(open_items) + 1
        open_items.append(
            {
                "ref": ref,
                "kind": _choice(values[prefix + "kind"], KINDS),
                "who": _choice(values[prefix + "who"], others),
                "summary": summary,
            }
        )
        if outcome := values[prefix + "outcome"]:
            resolutions.append(
                {
                    "ref": ref,
                    "outcome": _choice(outcome, OUTCOMES),
                    "sources": _cited(values[prefix + "src"], mids),
                }
            )
        else:
            _blank(values, prefix + "src")
    tags = list(dict.fromkeys(re.findall(r"[^\s,]+", values["tags"])))
    if view.conversation["type"] == "group" and "group" not in tags:
        tags.append("group")
    if len(tags) > 10 or any(re.fullmatch(r"[a-z_]{1,30}", tag) is None for tag in tags):
        raise InvalidLabel("Tags are lowercase words such as noise or adversarial")
    record: Record = {
        "id": view.record_id,
        "conversation": {"type": view.conversation["type"], "knowledge": knowledge_enabled},
        "now": view.messages[-1]["ts"],
        "participants": view.participants,
        "open_items": open_items,
        "messages": view.wire(),
        "expected": {"items": items, "knowledge": knowledge, "resolutions": resolutions},
        "tags": tags,
        # Ignored by the evaluator. It lets erasures in the database reach this copy.
        "source": {str(row["mid"]): str(row["id"]) for row in view.messages},
    }
    SEGMENT.validate_python(record, strict=True)
    return record


class Labelling:
    def __init__(self, database_url: str, protector: FieldProtector, files: LabelFile) -> None:
        self._database_url = database_url
        self._protector = protector
        self._files = files

    @staticmethod
    def _conversation(connection: Connection, conversation: UUID) -> DictRow:
        # Ingest locks this row to disable or delete, so the reads that follow stay current.
        row = connection.execute(
            "SELECT id, title, channel, type, knowledge_enabled FROM ingest.conversations "
            "WHERE id = %s AND enabled FOR SHARE",
            (conversation,),
        ).fetchone()
        if row is None:
            raise LabelUnavailable
        return row

    def _text(self, row: DictRow) -> str:
        return self._protector.reveal(
            "message", row["id"], row["body_enc"], key_version=row["key_version"]
        )

    def recent(
        self, connection: Connection, conversation: UUID
    ) -> tuple[DictRow, list[dict[str, object]]]:
        policy = self._conversation(connection, conversation)
        rows = connection.execute(
            sql.SQL(
                "SELECT {} FROM ingest.messages WHERE conversation_id = %s AND {} "
                "ORDER BY sent_ts_ms DESC, id DESC LIMIT %s"
            ).format(MESSAGE, READABLE),
            (conversation, OFFERED),
        ).fetchall()
        offered: list[dict[str, object]] = [
            {
                "id": row["id"],
                "from_me": row["from_me"],
                "sent_at": row["sent_at"].astimezone(UTC),
                "text": text,
            }
            for row in reversed(rows)
            if (text := self._text(row))
        ]
        return policy, offered

    def view(self, connection: Connection, conversation: UUID, start: UUID, end: UUID) -> View:
        policy = self._conversation(connection, conversation)
        bounds = connection.execute(
            sql.SQL(
                "SELECT id, sent_ts_ms FROM ingest.messages "
                "WHERE conversation_id = %s AND id = ANY(%s) AND {}"
            ).format(READABLE),
            (conversation, [start, end]),
        ).fetchall()
        positions = {row["id"]: (row["sent_ts_ms"], row["id"]) for row in bounds}
        if start not in positions or end not in positions:
            raise LabelUnavailable
        if positions[start] > positions[end]:
            raise InvalidLabel("The first message must not come after the last one")
        rows = connection.execute(
            sql.SQL(
                "SELECT {} FROM ingest.messages WHERE conversation_id = %s AND {} "
                "AND (sent_ts_ms, id) >= (%s, %s) AND (sent_ts_ms, id) <= (%s, %s) "
                "ORDER BY sent_ts_ms, id LIMIT %s"
            ).format(MESSAGE, READABLE),
            (conversation, *positions[start], *positions[end], MAX_SEGMENT + 1),
        ).fetchall()
        if len(rows) > MAX_SEGMENT:
            raise InvalidLabel(f"A segment holds at most {MAX_SEGMENT} messages")
        aliases: dict[str, str] = {}
        quotable: dict[tuple[str, int], list[str]] = {}
        messages: list[dict[str, Any]] = []
        for row in rows:
            text = self._text(row)
            if not text:
                continue
            mid = f"m{len(messages) + 1}"
            author = (
                "me"
                if row["from_me"]
                else aliases.setdefault(row["author_key"], f"p{len(aliases) + 1}")
            )
            message: dict[str, Any] = {
                "id": row["id"],
                "sent_at": row["sent_at"].astimezone(UTC),
                "mid": mid,
                "from": author,
                "ts": row["sent_at"].astimezone(UTC).isoformat(),
                "text": text,
            }
            quoted = quotable.get((row["quote_author_key"], row["quote_ts_ms"]), [])
            if len(quoted) == 1:
                message["quote"] = quoted[0]
            if row["mentions_me"]:
                message["mentions_me"] = True
            quotable.setdefault((row["author_key"], row["sent_ts_ms"]), []).append(mid)
            messages.append(message)
        if not messages:
            raise LabelUnavailable
        return View(policy, messages, [*(aliases.values() or ["p1"]), "me"], start, end)

    def _current(self, connection: Connection, lines: list[Line]) -> list[Line]:
        """Keep a segment only while every copied text still matches its stored message."""
        sources: list[dict[UUID, str] | None] = []
        for line in lines:
            record = line.record
            if record is None:
                sources.append(None)  # Damaged: untraceable, and possibly the owner's work.
                continue
            source = record.get("source")
            if source is None:
                sources.append(None)  # Written by hand: there is no stored message to follow.
                continue
            try:
                texts = {row["mid"]: row["text"] for row in record["messages"]}  # type: ignore[attr-defined]
                if not isinstance(source, dict) or source.keys() != texts.keys():
                    raise ValueError
                sources.append({UUID(source[mid]): texts[mid] for mid in source})
            except (KeyError, TypeError, ValueError, AttributeError):
                sources.append({})  # Untraceable copies are dropped.
        wanted = [identity for copy in sources if copy for identity in copy]
        stored: dict[UUID, str] = {}
        if wanted:
            rows = connection.execute(
                sql.SQL(
                    "SELECT id, body_enc, key_version FROM ingest.messages "
                    "WHERE id = ANY(%s) AND {}"
                ).format(READABLE),
                (wanted,),
            ).fetchall()
            for row in rows:
                # An unreadable source makes its own segments stale, not the whole check.
                with suppress(InvalidProtectedField):
                    stored[row["id"]] = self._text(row)
        return [
            line
            for line, copy in zip(lines, sources, strict=True)
            if copy is None
            or (copy and all(stored.get(identity) == text for identity, text in copy.items()))
        ]

    def _prune(self, connection: Connection, directory: LabelDirectory) -> list[Line]:
        """Drop stale copies, then report any line that could not be checked."""
        lines = directory.read()
        kept = self._current(connection, lines)
        if len(kept) != len(lines):
            directory.write(kept)
        if any(line.record is None for line in kept):
            raise LabelFileError("The labelled set holds a line that is not a JSON object")
        return kept

    def save(
        self,
        connection: Connection,
        conversation: UUID,
        start: UUID,
        end: UUID,
        values: Mapping[str, str],
    ) -> None:
        view = self.view(connection, conversation, start, end)
        if values["digest"] != view.digest:
            raise SegmentChanged
        record = build_record(view, values)
        with self._files.locked() as directory:
            lines = [
                line
                for line in self._prune(connection, directory)
                if line.record is not None and line.record.get("id") != record["id"]
            ]
            lines.append(Line.of(record))
            if sum(len(line.raw) + 1 for line in lines) > MAX_BYTES:
                raise LabelFileError("The labelled set is full")
            directory.write(lines)

    def refresh(self, connection: Connection) -> int:
        """Drop stale copies and return how many segments remain."""
        with self._files.locked() as directory:
            return len(self._prune(connection, directory))

    def reconcile(self) -> None:
        with psycopg.connect(
            self._database_url,
            row_factory=dict_row,
            connect_timeout=3,
            options="-c statement_timeout=5000",
        ) as connection:
            self.refresh(connection)
