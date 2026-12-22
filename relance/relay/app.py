"""Process entry point for the relay. Its only route is a health check."""

import asyncio
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import UUID

import httpx2
from fastapi import FastAPI, HTTPException

from relance.ingest.pull import stop_follower

from .actions import CommandRunner
from .service import Dispatcher, Relay, follow
from .store import RelayStore


def create_app(
    store: RelayStore,
    dispatch: Dispatcher,
    *,
    gateway_origin: str,
    self_token: str,
    send_token: str,
    owner: UUID,
) -> FastAPI:
    follower: asyncio.Task[None] | None = None

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        nonlocal follower
        # The gateway may take three five-second steps to confirm one send.
        async with httpx2.AsyncClient(
            base_url=gateway_origin, timeout=httpx2.Timeout(20.0, connect=5.0), trust_env=False
        ) as client:
            relay = Relay(store, client, send_token, owner, dispatch=dispatch)
            follower = asyncio.create_task(follow(relay, store, client, self_token))
            try:
                yield
            finally:
                await stop_follower(follower)

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)

    @app.get("/healthz")
    def health() -> dict[str, str]:
        if follower is None or follower.done() or not store.ready():
            raise HTTPException(status_code=503, detail="Relay unavailable")
        return {"status": "ok"}

    return app


def from_env() -> FastAPI:
    return create_app(
        RelayStore(os.environ["DATABASE_URL"]),
        CommandRunner(
            os.environ["DATABASE_URL"],
            os.environ.get("RELANCE_WEB_ORIGIN", "http://localhost:8000"),
        ),
        gateway_origin=os.environ["RELANCE_GATEWAY_ORIGIN"],
        self_token=Path(os.environ["RELANCE_GATEWAY_SELF_TOKEN_FILE"]).read_text().strip(),
        send_token=Path(os.environ["RELANCE_GATEWAY_SEND_TOKEN_FILE"]).read_text().strip(),
        owner=UUID(os.environ["RELANCE_SIGNAL_OWNER_ACI"]),
    )
