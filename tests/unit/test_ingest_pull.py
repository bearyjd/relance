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
