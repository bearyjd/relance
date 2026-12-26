"""The ntfy ping carries one fixed string, whatever the caller sends."""

import asyncio

import httpx2
import pytest

from relance.relay.gateway.app import GatewayTokens, create_app
from relance.relay.gateway.signal import SignalAdapter

TOKENS = GatewayTokens("example-ingest-" * 3, "example-self-" * 3, "example-send-" * 3)
TOPIC = "https://ntfy.example/private-topic"


def test_the_ping_takes_nothing_from_its_caller(monkeypatch: pytest.MonkeyPatch) -> None:
    published: list[httpx2.Request] = []

    def ntfy(request: httpx2.Request) -> httpx2.Response:
        published.append(request)
        return httpx2.Response(200)

    client_type = httpx2.AsyncClient
    gateway = create_app(SignalAdapter.__new__(SignalAdapter), TOKENS, ping_topic=TOPIC)

    async def run() -> None:
        async with client_type(
            transport=httpx2.ASGITransport(app=gateway), base_url="http://gateway"
        ) as relay:
            monkeypatch.setattr(
                httpx2,
                "AsyncClient",
                lambda **kwargs: client_type(transport=httpx2.MockTransport(ntfy), **kwargs),
            )
            response = await relay.post(
                "/ping?message=private",
                content=b'{"text":"private","topic":"https://other.example"}',
                headers={"Authorization": f"Bearer {TOKENS.send}", "Title": "private"},
            )
            assert response.status_code == 204

    asyncio.run(run())
    [sent] = published
    assert (sent.method, str(sent.url)) == ("POST", TOPIC)
    assert sent.content == b"Relance: new highlight"
    assert "private" not in str(sent.headers)
