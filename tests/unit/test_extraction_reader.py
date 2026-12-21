import asyncio
from uuid import uuid4

import httpx2
import pytest

from relance.extraction.reader import MAX_RESPONSE, IngestReader, IngestReadError


def test_reader_only_requests_scoped_get_routes() -> None:
    conversation = uuid4()
    message = uuid4()
    requested: list[str] = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        assert request.method == "GET"
        assert request.headers["Authorization"] == "Bearer fixture-token"
        assert request.headers["Accept-Encoding"] == "identity"
        requested.append(request.url.path)
        if request.url.path.endswith("/events"):
            assert request.url.params["after"] == "3"
            return httpx2.Response(
                200,
                json=[
                    {
                        "seq": 4,
                        "type": "message.created",
                        "conversation_id": str(conversation),
                        "message_id": str(message),
                        "contact_id": None,
                        "created_at": "2026-02-03T09:00:00Z",
                    }
                ],
            )
        if request.url.path.endswith("/messages"):
            return httpx2.Response(
                200,
                json=[
                    {
                        "id": str(message),
                        "from_me": True,
                        "author_key": "me",
                        "sent_at": "2026-02-03T09:00:00Z",
                        "sent_ts_ms": 10,
                        "kind": "text",
                        "quote_author_key": None,
                        "quote_ts_ms": None,
                        "mentions_me": False,
                        "expires_in_seconds": None,
                        "edited_at": None,
                        "text": "Synthetic text",
                    }
                ],
            )
        return httpx2.Response(404)

    async def exercise() -> None:
        reader = IngestReader(
            "http://ingest:8000", "fixture-token", transport=httpx2.MockTransport(respond)
        )
        try:
            events = await reader.events(3)
            assert events[0].message_id == message
            records = await reader.messages(conversation)
            assert records is not None and records[0].id == message
            assert "Synthetic text" not in repr(records[0])
            assert await reader.policy(conversation) is None
        finally:
            await reader.aclose()

    asyncio.run(exercise())
    assert requested == [
        "/v1/events",
        f"/v1/conversations/{conversation}/messages",
        f"/v1/conversations/{conversation}/policy",
    ]


@pytest.mark.parametrize(
    "reply",
    [
        httpx2.Response(302, headers={"Location": "http://example.test/"}),
        httpx2.Response(401, content=b"private fixture error"),
        httpx2.Response(200, headers={"Content-Encoding": "gzip"}, stream=httpx2.ByteStream(b"")),
        httpx2.Response(200, content=b"x" * (MAX_RESPONSE + 1)),
        httpx2.Response(200, content=b'{"seq":1,"seq":2}'),
        httpx2.Response(
            200,
            json=[
                {
                    "seq": 3,
                    "type": "message.created",
                    "conversation_id": None,
                    "message_id": None,
                    "contact_id": None,
                    "created_at": "2026-02-03T09:00:00Z",
                }
            ],
        ),
    ],
)
def test_redirects_and_invalid_batches_fail_closed(reply: httpx2.Response) -> None:
    seen: list[str] = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        seen.append(request.url.host)
        return reply

    async def exercise() -> None:
        reader = IngestReader(
            "http://ingest:8000", "fixture-token", transport=httpx2.MockTransport(respond)
        )
        try:
            with pytest.raises(IngestReadError) as failure:
                await reader.events(3)
            assert "private fixture error" not in str(failure.value)
        finally:
            await reader.aclose()

    asyncio.run(exercise())
    assert seen == ["ingest"]


def test_reader_rejects_nonorigin_urls_and_invalid_tokens() -> None:
    for origin, token in (
        ("http://user@ingest", "fixture-token"),
        ("http://ingest/custom", "fixture-token"),
        ("http://ingest", "bad token"),
        ("http://example.test", "fixture-token"),
        ("file:///etc", "fixture-token"),
    ):
        with pytest.raises(ValueError, match="Invalid ingest origin or bearer token"):
            IngestReader(origin, token)


def test_snapshot_requires_a_complete_response_for_requested_sources() -> None:
    conversation = uuid4()
    ids = {uuid4(), uuid4()}

    def respond(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == f"/v1/conversations/{conversation}/window"
        assert set(request.url.params.get_list("ids")) == {str(value) for value in ids}
        return httpx2.Response(
            200,
            json={
                "conversation_id": str(conversation),
                "captured_at": "2026-01-01T00:00:00Z",
                "quote_targets": {},
                "policy": {"channel": "signal", "type": "direct", "knowledge_enabled": False},
                "messages": [],
            },
        )

    async def exercise() -> None:
        reader = IngestReader(
            "http://ingest:8000", "fixture-token", transport=httpx2.MockTransport(respond)
        )
        try:
            with pytest.raises(IngestReadError, match="omitted a requested extraction source"):
                await reader.snapshot(conversation, ids)
        finally:
            await reader.aclose()

    asyncio.run(exercise())
