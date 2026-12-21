import asyncio
from collections.abc import AsyncIterator
from unittest.mock import MagicMock

import httpx2
import pytest

from relance.db.fields import InvalidProtectedField
from relance.ingest.pull import IngestUnavailable, pull_once, stream_frames


class Pieces(httpx2.AsyncByteStream):
    def __init__(self, *chunks: bytes) -> None:
        self.chunks = chunks

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self.chunks:
            yield chunk


def test_stream_processes_small_frames_without_waiting_for_eof() -> None:
    async def run() -> None:
        store = MagicMock()
        store.ingest.side_effect = [InvalidProtectedField("fixture"), None]
        transport = httpx2.MockTransport(
            lambda request: httpx2.Response(
                200,
                stream=Pieces(b'{"a":1}\n{"b":', b"2}\n"),
            )
        )
        async with httpx2.AsyncClient(transport=transport, base_url="http://gateway") as client:
            await pull_once(client, store, "example")
        assert [call.args[0] for call in store.ingest.call_args_list] == [{"a": 1}, {"b": 2}]

    asyncio.run(run())


@pytest.mark.parametrize("record", [b"[]\n", b"unfinished", b"{malformed}\n", b'{"a":1,"a":2}\n'])
def test_stream_rejects_invalid_frames(record: bytes) -> None:
    async def run() -> None:
        response = httpx2.Response(200, stream=Pieces(record))
        with pytest.raises(IngestUnavailable):
            async for _ in stream_frames(response):
                pytest.fail("Malformed record was delivered")

    asyncio.run(run())


def test_database_loss_closes_an_idle_gateway_stream(monkeypatch: pytest.MonkeyPatch) -> None:
    from unittest.mock import AsyncMock

    from relance.ingest.pull import follow

    async def run() -> None:
        subscribed = asyncio.Event()
        closed = asyncio.Event()

        class HoldOpen(httpx2.AsyncByteStream):
            async def __aiter__(self) -> AsyncIterator[bytes]:
                yield b'{"message":"Example"}\n'
                subscribed.set()
                await asyncio.Event().wait()

            async def aclose(self) -> None:
                closed.set()

        store = MagicMock()
        store.writer_ready = AsyncMock(side_effect=[True, False, False, False])
        transport = httpx2.MockTransport(lambda request: httpx2.Response(200, stream=HoldOpen()))
        client = httpx2.AsyncClient(transport=transport, base_url="http://gateway")
        monkeypatch.setattr("relance.ingest.pull.httpx2.AsyncClient", lambda **kwargs: client)
        monkeypatch.setattr("relance.ingest.pull.PROBE_INTERVAL", 0.01)
        task = asyncio.create_task(follow(store, "http://gateway", "example"))
        try:
            await asyncio.wait_for(subscribed.wait(), 1)
            await asyncio.wait_for(closed.wait(), 1)
            store.ingest.assert_called_once_with({"message": "Example"})
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run())
