import asyncio
import logging
from collections.abc import Callable
from typing import Any

import httpx2
import pytest

from relance.relay.gateway import link_health
from relance.relay.gateway.link_health import ALERT, PING, LinkHealth, publish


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


TOPIC = "https://ntfy.example/private-topic"


def fake_ntfy(monkeypatch: pytest.MonkeyPatch, answer: Callable[..., Any]) -> None:
    client_type = httpx2.AsyncClient
    monkeypatch.setattr(
        httpx2,
        "AsyncClient",
        lambda **kwargs: client_type(transport=httpx2.MockTransport(answer), **kwargs),
    )


async def stall(request: httpx2.Request) -> httpx2.Response:
    await asyncio.Event().wait()
    raise AssertionError("unreachable")


def unreachable(request: httpx2.Request) -> httpx2.Response:
    raise httpx2.ConnectError(f"cannot reach {request.url}")


def not_an_http_error(request: httpx2.Request) -> httpx2.Response:
    raise httpx2.InvalidURL(f"bad URL {request.url}")


@pytest.mark.parametrize(
    "answer",
    [
        stall,
        unreachable,
        not_an_http_error,
        lambda request: httpx2.Response(500),
        lambda request: httpx2.Response(302, headers={"Location": "http://ntfy.example/plain"}),
    ],
)
def test_a_failed_publish_is_bounded_tried_once_and_hides_the_url(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    answer: Callable[..., Any],
) -> None:
    calls: list[str] = []

    def counted(request: httpx2.Request) -> Any:
        calls.append(str(request.url))
        return answer(request)

    fake_ntfy(monkeypatch, counted)
    monkeypatch.setattr(link_health, "PUBLISH_WITHIN", 0.05)

    async def run() -> None:
        async with asyncio.timeout(5):
            await publish(TOPIC, PING, "Example failure")

    with caplog.at_level(logging.DEBUG):
        asyncio.run(run())
    assert calls == [TOPIC]
    assert "Example failure" in caplog.text
    assert "private-topic" not in caplog.text and "ntfy.example" not in caplog.text


def test_a_successful_publish_logs_no_url(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    fake_ntfy(monkeypatch, lambda request: httpx2.Response(200))
    with caplog.at_level(logging.DEBUG):
        asyncio.run(publish(TOPIC, PING, "Example failure"))
    assert "private-topic" not in caplog.text and "Example failure" not in caplog.text
