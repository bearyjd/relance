"""Provider-specific HTTPS tunnel for the worker's isolated network namespace."""

import asyncio
import ipaddress
import os
import socket
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from threading import BoundedSemaphore

from .subscription import Provider

HOSTS: dict[Provider, frozenset[bytes]] = {
    "claude": frozenset({b"api.anthropic.com"}),
    "codex": frozenset({b"chatgpt.com", b"auth.openai.com"}),
}
MAX_HEADER = 8192
MAX_CONNECTIONS_PER_RUN = 4
MAX_CONNECTIONS_PER_PROCESS = 16
_process_slots = BoundedSemaphore(MAX_CONNECTIONS_PER_PROCESS)


def destination(provider: Provider, header: bytes) -> str:
    method, authority, version = header.split(b"\r\n", 1)[0].split(b" ")
    host, separator, port = authority.lower().partition(b":")
    if (
        method != b"CONNECT"
        or version not in {b"HTTP/1.0", b"HTTP/1.1"}
        or separator != b":"
        or port != b"443"
        or host not in HOSTS[provider]
    ):
        raise ValueError("Provider destination is outside the allowlist")
    return host.decode("ascii")


async def public_connection(host: str) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    entries = await asyncio.get_running_loop().getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    for family, _, _, _, peer in entries:
        if family != socket.AF_INET:
            continue
        address = ipaddress.ip_address(peer[0])
        if not address.is_global or address.is_multicast or address.is_reserved:
            continue
        try:
            return await asyncio.open_connection(
                str(address), 443, family=family, flags=socket.AI_NUMERICHOST
            )
        except OSError:
            continue
    raise OSError("No public address reachable for the provider")


async def relay(
    client_in: asyncio.StreamReader,
    client_out: asyncio.StreamWriter,
    server_in: asyncio.StreamReader,
    server_out: asyncio.StreamWriter,
) -> None:
    async def pipe(source: asyncio.StreamReader, target: asyncio.StreamWriter) -> None:
        while data := await source.read(64 * 1024):
            target.write(data)
            await target.drain()
        if target.can_write_eof():
            target.write_eof()

    async with asyncio.TaskGroup() as group:
        group.create_task(pipe(client_in, server_out))
        group.create_task(pipe(server_in, client_out))


async def close(writer: asyncio.StreamWriter) -> None:
    writer.close()
    try:
        async with asyncio.timeout(1):
            await writer.wait_closed()
    except (OSError, TimeoutError, asyncio.CancelledError) as error:
        writer.transport.abort()
        if isinstance(error, asyncio.CancelledError):
            raise


async def tunnel(
    provider: Provider, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
) -> None:
    try:
        try:
            async with asyncio.timeout(8):
                expected = provider.encode("ascii") + b"\n"
                if await reader.readexactly(len(expected)) != expected:
                    raise ValueError("The worker selected a different provider")
                header = await reader.readuntil(b"\r\n\r\n")
                if len(header) > MAX_HEADER:
                    raise ValueError("Proxy headers too large")
                upstream_in, upstream_out = await public_connection(destination(provider, header))
        except (
            ValueError,
            OSError,
            TimeoutError,
            asyncio.IncompleteReadError,
            asyncio.LimitOverrunError,
        ):
            writer.write(b"HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\n")
            with suppress(OSError):
                await writer.drain()
            return
        try:
            writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
            await writer.drain()
            with suppress(OSError, TimeoutError, ExceptionGroup):
                async with asyncio.timeout(90):
                    await relay(reader, writer, upstream_in, upstream_out)
        finally:
            await close(upstream_out)
    finally:
        await close(writer)


@asynccontextmanager
async def listener(provider: Provider, path: Path) -> AsyncIterator[None]:
    parent = path.parent.stat()
    if parent.st_uid != os.geteuid() or parent.st_mode & 0o077:
        raise ValueError("Use a private, owner-only directory for the proxy socket")
    clients: dict[asyncio.Task[None], asyncio.StreamWriter] = {}
    stopping = False

    def finished(task: asyncio.Task[None]) -> None:
        del clients[task]
        _process_slots.release()
        if not task.cancelled():
            task.exception()

    def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if stopping or len(clients) >= MAX_CONNECTIONS_PER_RUN:
            writer.transport.abort()
            return
        if not _process_slots.acquire(blocking=False):
            writer.transport.abort()
            return
        task = asyncio.create_task(tunnel(provider, reader, writer))
        clients[task] = writer
        task.add_done_callback(finished)

    with socket.socket(socket.AF_UNIX) as bound:
        bound.bind(str(path))
        try:
            path.chmod(0o600)
            server = await asyncio.start_unix_server(
                handle, sock=bound, limit=MAX_HEADER, backlog=MAX_CONNECTIONS_PER_RUN
            )
            try:
                yield
            finally:
                stopping = True
                server.close()
                active = tuple(clients.items())
                for task, writer in active:
                    writer.transport.abort()
                    task.cancel()
                await asyncio.gather(*(task for task, _ in active), return_exceptions=True)
                await server.wait_closed()
        finally:
            path.unlink(missing_ok=True)


async def serve(provider: Provider, path: Path) -> None:
    async with listener(provider, path):
        await asyncio.Event().wait()


def main() -> int:
    if len(sys.argv) != 3 or sys.argv[1] not in {"claude", "codex"}:
        print("Choose the provider and a private proxy socket path", file=sys.stderr)
        return 2
    provider: Provider = "claude" if sys.argv[1] == "claude" else "codex"
    try:
        asyncio.run(serve(provider, Path(sys.argv[2])))
    except KeyboardInterrupt:
        return 0
    except (OSError, ValueError):
        print("Unable to start the provider proxy", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
