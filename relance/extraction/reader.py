"""Bounded read-only ingest API client for extraction consumers."""

import asyncio
from collections.abc import Mapping
from typing import Annotated, Literal, TypeVar
from uuid import UUID

import httpx2
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from relance.json_wire import decode_wire

MAX_RESPONSE = 4 * 1024 * 1024
MAX_CURSOR = 2**63 - 1
PRIVATE_HTTP = frozenset({"ingest", "localhost", "127.0.0.1", "::1"})
T = TypeVar("T")


class IngestReadError(RuntimeError):
    """Generic read failure that omits private request and response details."""


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Event(Record):
    seq: Annotated[int, Field(gt=0, le=MAX_CURSOR)]
    type: str
    conversation_id: UUID | None
    message_id: UUID | None
    contact_id: UUID | None
    created_at: AwareDatetime


class Message(Record):
    id: UUID
    from_me: bool
    author_key: str
    sent_at: AwareDatetime
    sent_ts_ms: int
    kind: Literal["text", "voice_note", "attachment", "sticker", "poll", "contact_card"]
    quote_author_key: str | None
    quote_ts_ms: int | None
    mentions_me: bool
    expires_in_seconds: int | None
    edited_at: AwareDatetime | None
    text: str | None = Field(repr=False)


class ConversationPolicy(Record):
    channel: Literal["signal", "whatsapp"]
    type: Literal["direct", "group"]
    knowledge_enabled: bool


class Snapshot(Record):
    conversation_id: UUID
    captured_at: AwareDatetime
    knowledge_generation: Annotated[int, Field(ge=1)] | None = None
    quote_targets: Annotated[dict[UUID, UUID], Field(max_length=50)]
    oversized_ids: Annotated[list[UUID], Field(max_length=30)] = Field(default_factory=list)
    policy: ConversationPolicy
    peer: UUID | None = None
    messages: Annotated[list[Message], Field(max_length=50)]


EVENTS = TypeAdapter(list[Event])
MESSAGES = TypeAdapter(list[Message])
POLICY = TypeAdapter(ConversationPolicy)
SNAPSHOT = TypeAdapter(Snapshot | None)


class IngestReader:
    def __init__(
        self, origin: str, token: str, *, transport: httpx2.AsyncBaseTransport | None = None
    ) -> None:
        url = httpx2.URL(origin)
        if (
            url.scheme not in {"http", "https"}
            or not url.host
            or (url.scheme == "http" and url.host not in PRIVATE_HTTP)
            or url.userinfo
            or url.path not in {"", "/"}
            or url.query
            or url.fragment
            or not token
            or any(not 33 <= ord(char) <= 126 for char in token)
        ):
            raise ValueError("Invalid ingest origin or bearer token")
        self._client = httpx2.AsyncClient(
            base_url=url,
            headers={"Authorization": f"Bearer {token}", "Accept-Encoding": "identity"},
            timeout=5,
            follow_redirects=False,
            trust_env=False,
            transport=transport,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def events(self, after: int, limit: int = 100) -> list[Event]:
        if (
            type(after) is not int
            or type(limit) is not int
            or not 0 <= after <= MAX_CURSOR
            or not 1 <= limit <= 1000
        ):
            raise ValueError("Invalid ingest event cursor or limit")
        batch = await self._get("/v1/events", EVENTS, {"after": after, "limit": limit})
        if batch is None or len(batch) > limit:
            raise IngestReadError("Invalid ingest event batch")
        for event in batch:
            if event.seq <= after:
                raise IngestReadError("Ingest event sequence must advance")
            after = event.seq
        return batch

    async def messages(self, conversation: UUID, limit: int = 50) -> list[Message] | None:
        if not isinstance(conversation, UUID) or type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("Invalid ingest conversation or message limit")
        records = await self._get(
            f"/v1/conversations/{conversation}/messages",
            MESSAGES,
            {"limit": limit},
            allow_missing=True,
        )
        if records is not None and len(records) > limit:
            raise IngestReadError("Invalid ingest message batch")
        return records

    async def policy(self, conversation: UUID) -> ConversationPolicy | None:
        if not isinstance(conversation, UUID):
            raise ValueError("Invalid ingest conversation")
        return await self._get(
            f"/v1/conversations/{conversation}/policy", POLICY, allow_missing=True
        )

    async def snapshot(self, conversation: UUID, ids: set[UUID]) -> Snapshot | None:
        if (
            not isinstance(conversation, UUID)
            or not 1 <= len(ids) <= 30
            or any(not isinstance(source, UUID) for source in ids)
        ):
            raise ValueError("Invalid conversation or extraction source count")
        snapshot = await self._get(
            f"/v1/conversations/{conversation}/window",
            SNAPSHOT,
            {"ids": [str(value) for value in sorted(ids)]},
        )
        if snapshot is not None:
            if snapshot.conversation_id != conversation:
                raise IngestReadError("Ingest returned another conversation")
            if not ids.issubset(row.id for row in snapshot.messages):
                raise IngestReadError("Ingest omitted a requested extraction source")
        return snapshot

    async def _get(
        self,
        path: str,
        adapter: TypeAdapter[T],
        params: Mapping[str, int | list[str]] | None = None,
        *,
        allow_missing: bool = False,
    ) -> T | None:
        try:
            async with (
                asyncio.timeout(10),
                self._client.stream("GET", path, params=params) as response,
            ):
                if response.status_code == 404 and allow_missing:
                    return None
                response.raise_for_status()
                if response.headers.get("Content-Encoding", "identity").lower() != "identity":
                    raise IngestReadError("Unexpected ingest response encoding")
                payload = bytearray()
                async for chunk in response.aiter_bytes(64 * 1024):
                    if len(payload) + len(chunk) > MAX_RESPONSE:
                        raise IngestReadError("Ingest response exceeded its size limit")
                    payload.extend(chunk)
            # The wire decoder rejects duplicate keys and non-finite numbers. Pydantic then
            # validates strict JSON booleans, integers and UUID/timestamp wire encodings.
            decode_wire(payload)
            return adapter.validate_json(payload)
        except (httpx2.HTTPError, TimeoutError, ValidationError, ValueError, RecursionError):
            raise IngestReadError("Could not read or validate the ingest response") from None
