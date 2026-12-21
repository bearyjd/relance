"""Build a single-conversation extraction request with local identifiers."""

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from uuid import UUID

from .provider import ExtractionInput, OpenItem
from .provider import Message as PromptMessage
from .reader import ConversationPolicy, Message

MAX_NEW = 30
MAX_CONTEXT = 20
MAX_OPEN_ITEMS = 100


class UnavailableWindow(ValueError):
    """The requested messages are not all available in one enabled window."""


@dataclass(frozen=True)
class OpenReference:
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
    request: ExtractionInput = field(repr=False)
    sources: dict[str, SourceVersion] = field(repr=False)
    participants: dict[str, UUID | None] = field(repr=False)
    references: dict[int, int] = field(repr=False)


def build_window(
    policy: ConversationPolicy | None,
    records: list[Message],
    new_ids: set[UUID],
    open_items: list[OpenReference],
    *,
    now: datetime,
    timezone: str,
) -> Window:
    if policy is None:
        raise UnavailableWindow("The conversation is unavailable for extraction")
    if (
        not 0 < len(new_ids) <= MAX_NEW
        or len(open_items) > MAX_OPEN_ITEMS
        or now.utcoffset() is None
    ):
        raise UnavailableWindow("Invalid extraction window size or timestamp")
    ordered = sorted(records, key=lambda row: (row.sent_ts_ms, row.id))
    if len({row.id for row in ordered}) != len(ordered):
        raise UnavailableWindow("Ingest snapshot contains duplicate messages")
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
    by_quote: dict[tuple[str, int], list[str]] = defaultdict(list)
    for index, row in enumerate(context + fresh, start=1):
        mid = f"m{index}"
        try:
            author = None if row.from_me else UUID(row.author_key)
        except ValueError:
            raise UnavailableWindow("Ingest snapshot contains an invalid author") from None
        sources[mid] = SourceVersion(
            row.id, author, row.edited_at, row.quote_author_key, row.quote_ts_ms
        )
        by_quote[(row.author_key, row.sent_ts_ms)].append(mid)

    messages: list[PromptMessage] = []
    for (mid, source), row in zip(sources.items(), context + fresh, strict=True):
        message: PromptMessage = {
            "mid": mid,
            "from": participant(source.author),
            "ts": row.sent_at.isoformat(),
            "text": row.text or "",
            "mentions_me": row.mentions_me,
        }
        if row.quote_author_key is not None and row.quote_ts_ms is not None:
            quote = by_quote.get((row.quote_author_key, row.quote_ts_ms), [])
            if len(quote) == 1 and quote[0] != mid:
                message["quote"] = quote[0]
        messages.append(message)

    if len({item.ref for item in open_items}) != len(open_items):
        raise UnavailableWindow("Open item references must be unique")
    prompt_items: list[OpenItem] = []
    references: dict[int, int] = {}
    for local_ref, item in enumerate(sorted(open_items, key=lambda row: row.ref), start=1):
        references[local_ref] = item.ref
        prompt_items.append(
            {
                "ref": local_ref,
                "kind": item.kind,
                "who": participant(item.identity),
                "summary": item.summary,
            }
        )
    request: ExtractionInput = {
        "now": now.isoformat(),
        "timezone": timezone,
        "conversation": {"type": policy.type, "knowledge": policy.knowledge_enabled},
        "participants": list(participants),
        "open_items": prompt_items,
        "examples": [],
        "context": messages[: len(context)],
        "new": messages[len(context) :],
    }
    return Window(request, sources, participants, references)
