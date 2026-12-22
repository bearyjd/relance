"""Process entry point for the relay: the self stream and the highlights scheduler.

Its only routes are a health check and task states.
"""

import asyncio
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import UUID

import httpx2
from fastapi import FastAPI, HTTPException
from fastapi.responses import PlainTextResponse

from relance.ingest.pull import stop_follower
from relance.metrics import Sample, exposition

from .actions import CommandRunner
from .highlights import Rules, web_origin
from .scheduler import Scheduler
from .service import ZONE, Dispatcher, Relay, follow
from .store import RelayStore


def create_app(
    store: RelayStore,
    dispatch: Dispatcher,
    *,
    gateway_origin: str,
    self_token: str,
    send_token: str,
    owner: UUID,
    origin: str,
) -> FastAPI:
    follower: asyncio.Task[None] | None = None
    scheduled: asyncio.Task[None] | None = None

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        nonlocal follower, scheduled
        # The gateway may take three five-second steps to confirm one send.
        async with httpx2.AsyncClient(
            base_url=gateway_origin, timeout=httpx2.Timeout(20.0, connect=5.0), trust_env=False
        ) as client:
            relay = Relay(store, client, send_token, owner, dispatch=dispatch)
            scheduler = Scheduler(relay, store, Rules(ZONE), origin)
            follower = asyncio.create_task(follow(relay, store, client, self_token))
            scheduled = asyncio.create_task(scheduler.run())
            try:
                yield
            finally:
                try:
                    await scheduler.stop(scheduled)
                finally:
                    await stop_follower(follower)

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)

    @app.get("/healthz")
    def health() -> dict[str, str]:
        if any(task is None or task.done() for task in (follower, scheduled)) or not store.ready():
            raise HTTPException(status_code=503, detail="Relay unavailable")
        return {"status": "ok"}

    @app.get("/metrics")
    def metrics() -> PlainTextResponse:
        tasks = {"self_stream": follower, "scheduler": scheduled}
        return exposition(
            Sample("task_running", task is not None and not task.done(), {"task": name})
            for name, task in tasks.items()
        )

    return app


def from_env() -> FastAPI:
    origin = web_origin(os.environ.get("RELANCE_WEB_ORIGIN", "http://localhost:8000"))
    return create_app(
        RelayStore(os.environ["DATABASE_URL"]),
        CommandRunner(os.environ["DATABASE_URL"], origin),
        gateway_origin=os.environ["RELANCE_GATEWAY_ORIGIN"],
        self_token=Path(os.environ["RELANCE_GATEWAY_SELF_TOKEN_FILE"]).read_text().strip(),
        send_token=Path(os.environ["RELANCE_GATEWAY_SEND_TOKEN_FILE"]).read_text().strip(),
        owner=UUID(os.environ["RELANCE_SIGNAL_OWNER_ACI"]),
        origin=origin,
    )
