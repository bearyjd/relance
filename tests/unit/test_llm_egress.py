import asyncio
import socket
from unittest.mock import AsyncMock

import pytest

from relance.extraction import egress
from relance.extraction.subscription import Provider


@pytest.mark.parametrize(
    "provider,line",
    [
        ("claude", b"CONNECT chatgpt.com:443 HTTP/1.1"),
        ("codex", b"CONNECT chatgpt.com:8443 HTTP/1.1"),
        ("codex", b"GET https://chatgpt.com/ HTTP/1.1"),
        ("claude", b"CONNECT internal.example.test:443 HTTP/1.1"),
    ],
)
def test_provider_tunnel_accepts_only_its_https_destinations(
    provider: Provider, line: bytes
) -> None:
    with pytest.raises(ValueError, match="outside the allowlist"):
        egress.destination(provider, line + b"\r\n\r\n")
    assert (
        egress.destination("claude", b"CONNECT API.ANTHROPIC.COM:443 HTTP/1.1\r\n\r\n")
        == "api.anthropic.com"
    )


def test_private_addresses_are_never_dialed(monkeypatch: pytest.MonkeyPatch) -> None:
    async def run() -> None:
        loop = asyncio.get_running_loop()
        addresses = [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", 443)),
        ]
        monkeypatch.setattr(loop, "getaddrinfo", AsyncMock(return_value=addresses))
        connect = AsyncMock()
        monkeypatch.setattr(asyncio, "open_connection", connect)
        with pytest.raises(OSError, match="No public address"):
            await egress.public_connection("api.anthropic.com")
        connect.assert_not_called()

    asyncio.run(run())


def test_socket_tunnel_denies_other_providers_and_relays_opaque_bytes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def upstream(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        assert await reader.readexactly(5) == b"hello"
        writer.write(b"reply")
        await writer.drain()
        await egress.close(writer)

    async def proxy(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await egress.tunnel("claude", reader, writer)

    async def run() -> None:
        upstream_server = await asyncio.start_server(upstream, "127.0.0.1", 0)
        proxy_server = await asyncio.start_server(proxy, "127.0.0.1", 0)
        assert upstream_server.sockets and proxy_server.sockets
        endpoint = upstream_server.sockets[0].getsockname()[1]
        proxy_port = proxy_server.sockets[0].getsockname()[1]
        dialed: list[str] = []

        async def connect(host: str) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
            dialed.append(host)
            return await asyncio.open_connection("127.0.0.1", endpoint)

        monkeypatch.setattr(egress, "public_connection", connect)
        async with upstream_server, proxy_server:
            for prefix in (b"codex\n", b"claude\n"):
                reader, writer = await asyncio.open_connection("127.0.0.1", proxy_port)
                try:
                    writer.write(prefix + b"CONNECT api.anthropic.com:443 HTTP/1.1\r\n\r\n")
                    await writer.drain()
                    response = await reader.readuntil(b"\r\n\r\n")
                    if prefix == b"codex\n":
                        assert b"403" in response and not dialed
                    else:
                        assert b"200" in response and dialed == ["api.anthropic.com"]
                        writer.write(b"hello")
                        await writer.drain()
                        assert await reader.readexactly(5) == b"reply"
                finally:
                    await egress.close(writer)

    asyncio.run(run())
