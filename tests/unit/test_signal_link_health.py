import asyncio

import httpx2
import pytest

from relance.relay.gateway.link_health import ALERT, LinkHealth


def test_alert_resets_after_a_received_frame(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []

    def publish(request: httpx2.Request) -> httpx2.Response:
        calls.append(request.content)
        return httpx2.Response(200)

    async def run() -> None:
        health = LinkHealth(60, "https://example.test/topic")
        await health.unavailable()
        await health.unavailable()
        health.received()
        await health.unavailable()
        await LinkHealth(60).unavailable()

    client_type = httpx2.AsyncClient
    monkeypatch.setattr(
        httpx2,
        "AsyncClient",
        lambda **kwargs: client_type(transport=httpx2.MockTransport(publish), **kwargs),
    )
    asyncio.run(run())
    assert calls == [ALERT.encode(), ALERT.encode()]
    with pytest.raises(ValueError, match="HTTPS"):
        LinkHealth(60, "http://example.test/topic")
    with pytest.raises(ValueError, match="interval"):
        LinkHealth(0)
