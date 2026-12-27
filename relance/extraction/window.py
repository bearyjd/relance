"""Build a single-conversation extraction request with local identifiers."""

import json
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from uuid import UUID

from relance.ingest.versions import SourceRevision

from .examples import MAX_EXAMPLES, ScopedExample
from .provider import ExtractionInput, OpenItem
from .provider import Message as PromptMessage
from .reader import Snapshot

MAX_NEW = 30
MAX_CONTEXT = 20
MAX_OPEN_ITEMS = 100
MAX_WINDOW_BYTES = 128 * 1024


class UnavailableWindow(ValueError):
    """The requested messages are not all available in one enabled window."""


class OversizedSources(UnavailableWindow):
    def __init__(self, ids: frozenset[UUID]) -> None:
        super().__init__("One or more fresh extraction sources exceed the body limit")
        self.ids = ids


@dataclass(frozen=True)
class OpenReference:
    conversation_id: UUID
    ref: int
    kind: str
    identity: UUID | None
    summary: str = field(repr=False)


@dataclass(frozen=True)
class SourceVersion:
    message_id: UUID
    author: UUID | None
    edited_at: datetime | None
    quote_author: str | None
    quote_timestamp: int | None


@dataclass(frozen=True)
class Window:
    conversation_id: UUID
    new_sources: frozenset[str]
    prompt: ExtractionInput = field(repr=False)
    sources: dict[str, SourceVersion] = field(repr=False)
    participants: dict[str, UUID | None] = field(repr=False)
    references: dict[int, int] = field(repr=False)
    knowledge_generation: int | None = None
    # Every message behind the examples in the prompt.
    example_sources: frozenset[SourceRevision] = field(default=frozenset(), repr=False)
    # Those whose text had already expired when the prompt was built.
    expired_sources: frozenset[UUID] = field(default=frozenset(), repr=False)


def build_window(
    snapshot: Snapshot | None,
    new_ids: set[UUID],
    open_items: list[OpenReference],
    *,
    timezone: str,
    examples: Sequence[ScopedExample] = (),
) -> Window:
    if snapshot is None:
        raise UnavailableWindow("The conversation is unavailable for extraction")
    policy = snapshot.policy
    now = snapshot.captured_at
    if not 0 < len(new_ids) <= MAX_NEW or len(open_items) > MAX_OPEN_ITEMS:
        raise UnavailableWindow("Invalid extraction window size")
    if any(item.conversation_id != snapshot.conversation_id for item in open_items):
        raise UnavailableWindow("Open items must belong to the extraction conversation")
    if len(examples) > MAX_EXAMPLES or any(
        row.conversation_id != snapshot.conversation_id for row in examples
    ):
        raise UnavailableWindow("Examples must belong to the extraction conversation")
    ordered = sorted(snapshot.messages, key=lambda row: (row.sent_ts_ms, row.id))
    if len({row.id for row in ordered}) != len(ordered):
        raise UnavailableWindow("Ingest snapshot contains duplicate messages")
    oversized = new_ids.intersection(snapshot.oversized_ids)
    if oversized:
        raise OversizedSources(frozenset(oversized))
    fresh = [row for row in ordered if row.id in new_ids and row.text]
    if len(fresh) != len(new_ids):
        raise UnavailableWindow("A new extraction source is outside the available snapshot")
    first = fresh[0]
    oldest = now - timedelta(hours=72)
    context = [
        row
        for row in ordered
        if (row.sent_ts_ms, row.id) < (first.sent_ts_ms, first.id)
        and row.sent_at >= oldest
        and row.text
    ][-MAX_CONTEXT:]
    participants: dict[str, UUID | None] = {"me": None}
    aliases: dict[UUID | None, str] = {None: "me"}

    def participant(identity: UUID | None) -> str:
        if identity not in aliases:
            name = f"p{len(participants)}"
            aliases[identity] = name
            participants[name] = identity
        return aliases[identity]

    sources: dict[str, SourceVersion] = {}
    aliases_by_id: dict[UUID, str] = {}
    for index, row in enumerate(context + fresh, start=1):
        mid = f"m{index}"
        try:
            author = None if row.from_me else UUID(row.author_key)
        except ValueError:
            raise UnavailableWindow("Ingest snapshot contains an invalid author") from None
        sources[mid] = SourceVersion(
            row.id, author, row.edited_at, row.quote_author_key, row.quote_ts_ms
        )
        aliases_by_id[row.id] = mid

    messages: list[PromptMessage] = []
    for (mid, source), row in zip(sources.items(), context + fresh, strict=True):
        message: PromptMessage = {
            "mid": mid,
            "from": participant(source.author),
            "ts": row.sent_at.isoformat(),
            "text": row.text or "",
            "mentions_me": row.mentions_me,
        }
        target = snapshot.quote_targets.get(row.id)
        if target is not None and target in aliases_by_id:
            quoted = next(other for other in context + fresh if other.id == target)
            if (
                quoted.sent_ts_ms < row.sent_ts_ms
                and quoted.sent_ts_ms == row.quote_ts_ms
                and quoted.author_key == row.quote_author_key
            ):
                message["quote"] = aliases_by_id[target]
        messages.append(message)

    if len({item.ref for item in open_items}) != len(open_items):
        raise UnavailableWindow("Open item references must be unique")
    prompt_items: list[OpenItem] = []
    references: dict[int, int] = {}
    unknown = None
    for local_ref, item in enumerate(sorted(open_items, key=lambda row: row.ref), start=1):
        if item.identity is None and unknown is None:
            unknown = f"p{len(participants)}"
            participants[unknown] = None
        references[local_ref] = item.ref
        prompt_items.append(
            {
                "ref": local_ref,
                "kind": item.kind,
                "who": unknown
                if item.identity is None and unknown is not None
                else participant(item.identity),
                "summary": item.summary,
            }
        )
    request: ExtractionInput = {
        "now": now.isoformat(),
        "timezone": timezone,
        "conversation": {"type": policy.type, "knowledge": policy.knowledge_enabled},
        "participants": list(participants),
        "open_items": prompt_items,
        "examples": [row.example.model_dump() for row in examples],
        "context": messages[: len(context)],
        "new": messages[len(context) :],
    }
    _fit_context(request, sources, references)
    used = {
        "me",
        *(row["from"] for row in request["context"] + request["new"]),
        *(row["who"] for row in prompt_items),
    }
    participants = {alias: identity for alias, identity in participants.items() if alias in used}
    if policy.type == "direct" and list(participants) == ["me"]:
        participants["p1"] = snapshot.peer
    request["participants"] = list(participants)
    shown = examples[: len(request["examples"])]
    return Window(
        snapshot.conversation_id,
        frozenset(message["mid"] for message in request["new"]),
        request,
        sources,
        participants,
        references,
        snapshot.knowledge_generation,
        frozenset(source for row in shown for source in row.sources),
        frozenset(source for row in shown for source in row.expired),
    )


def _fit_context(
    request: ExtractionInput, sources: dict[str, SourceVersion], references: dict[int, int]
) -> None:
    while len(json.dumps(request, ensure_ascii=True, allow_nan=False)) > MAX_WINDOW_BYTES:
        if request["examples"]:
            request["examples"].pop()
            continue
        if not request["context"] and request["open_items"]:
            del references[request["open_items"].pop()["ref"]]
            continue
        if not request["context"]:
            raise UnavailableWindow("The new extraction batch exceeds its serialized size limit")
        removed = request["context"].pop(0)["mid"]
        del sources[removed]
        for message in request["context"] + request["new"]:
            if message.get("quote") == removed:
                del message["quote"]
