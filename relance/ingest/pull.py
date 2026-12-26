"""Persist gateway events only while PostgreSQL is available."""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import suppress
from uuid import UUID

import httpx2
import psycopg

from relance.db.fields import InvalidProtectedField
from relance.json_wire import decode_wire
from relance.logs import log_event

from .envelope import Json
from .store import IngestStore

logger = logging.getLogger(__name__)
MAX_FRAME = 2 * 1024 * 1024
PROBE_INTERVAL = 2.0


class IngestUnavailable(RuntimeError):
    """The source connection or database is temporarily unavailable."""


async def stream_frames(response: httpx2.Response) -> AsyncIterator[Json]:
    pending = bytearray()
    async for chunk in response.aiter_bytes():
        pending.extend(chunk)
        while (end := pending.find(b"\n")) >= 0:
            if end > MAX_FRAME:
                raise IngestUnavailable("Gateway frame exceeded its size limit")
            try:
                frame = decode_wire(pending[:end])
            except (ValueError, RecursionError):
                raise IngestUnavailable("Gateway stream contained an invalid record") from None
            del pending[: end + 1]
            if not isinstance(frame, dict):
                raise IngestUnavailable("Gateway stream contained an invalid record")
            yield frame
        if len(pending) > MAX_FRAME:
            raise IngestUnavailable("Gateway frame exceeded its size limit")
    if pending:
        raise IngestUnavailable("Gateway stream ended mid-record")


async def pull_once(client: httpx2.AsyncClient, store: IngestStore, token: str) -> None:
    write: asyncio.Task[UUID | None] | None = None
    try:
        async with client.stream(
            "GET",
            "/events/ingest",
            headers={"Authorization": f"Bearer {token}"},
        ) as response:
            response.raise_for_status()
            async for frame in stream_frames(response):
                write = asyncio.create_task(asyncio.to_thread(store.ingest, frame))
                try:
                    await asyncio.shield(write)
                except InvalidProtectedField:
                    # A malformed record must not interrupt ingestion of later records.
                    log_event(logger, logging.WARNING, "ingest_record_rejected")
                    continue
    finally:
        # The HTTP subscription closes before waiting for any write still
        # running after cancellation. Do not reconnect ahead of that write.
        if write is not None and not write.done():
            with suppress(psycopg.Error, InvalidProtectedField):
                await write


async def wait_for_database_loss(store: IngestStore) -> None:
    while True:
        await asyncio.sleep(PROBE_INTERVAL)
        if not await store.writer_ready():
            raise IngestUnavailable("Ingest database is unavailable")


async def follow(store: IngestStore, origin: str, token: str) -> None:
    # The private gateway stream is often idle. PostgreSQL is probed independently.
    timeout = httpx2.Timeout(5.0, read=None)
    async with httpx2.AsyncClient(base_url=origin, timeout=timeout, trust_env=False) as client:
        while True:
            if await store.writer_ready():
                session = asyncio.create_task(pull_once(client, store, token))
                health = asyncio.create_task(wait_for_database_loss(store))
                active = {session, health}
                try:
                    await asyncio.wait(active, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    for task in active:
                        task.cancel()
                    results = await asyncio.gather(*active, return_exceptions=True)
                for result in results:
                    if not isinstance(result, Exception):
                        continue
                    log_event(
                        logger,
                        logging.WARNING,
                        "gateway_stream_interrupted",
                        error=type(result),
                    )
                    if not isinstance(
                        result,
                        (IngestUnavailable, httpx2.HTTPError, psycopg.Error),
                    ):
                        raise IngestUnavailable(
                            "Ingest stopped after an unexpected error"
                        ) from None
            await asyncio.sleep(PROBE_INTERVAL)


async def stop_follower(task: asyncio.Task[None]) -> None:
    task.cancel()
    with suppress(asyncio.CancelledError):
        await task
