"""Private read API and process entry point for the ingest service."""

import asyncio
import os
import secrets
from collections.abc import AsyncIterator, Callable, Coroutine
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any
from uuid import UUID

import psycopg
from fastapi import FastAPI, Header, HTTPException, Query
from fastapi.responses import PlainTextResponse

from relance.db.fields import FieldProtector, InvalidProtectedField
from relance.metrics import Sample, exposition

from .matrix import MatrixReader, follow_rooms, user_ids
from .matrix_store import MatrixStore
from .pull import follow, stop_follower
from .store import IngestStore


def create_app(
    store: IngestStore,
    read_token: str,
    *,
    gateway_origin: str | None = None,
    gateway_token: str | None = None,
    bridge: Callable[[], Coroutine[None, None, None]] | None = None,
) -> FastAPI:
    if not read_token:
        raise ValueError("Ingest needs a read token")
    if (gateway_origin is None) != (gateway_token is None):
        raise ValueError("Configure the gateway origin and ingest token together")

    follower: asyncio.Task[None] | None = None

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        nonlocal follower
        tasks = []
        if gateway_origin is not None and gateway_token is not None:
            follower = asyncio.create_task(follow(store, gateway_origin, gateway_token))
            tasks.append(follower)
        if bridge is not None:
            tasks.append(asyncio.create_task(bridge()))
        try:
            yield
        finally:
            for task in tasks:
                await stop_follower(task)

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)

    def authorize(authorization: str) -> None:
        if not secrets.compare_digest(authorization.encode(), f"Bearer {read_token}".encode()):
            raise HTTPException(status_code=401, detail="Unauthorized")

    @app.get("/healthz")
    def health() -> dict[str, str]:
        if not store.ready():
            raise HTTPException(status_code=503, detail="Ingest database unavailable")
        return {"status": "ok"}

    @app.get("/metrics")
    def metrics() -> PlainTextResponse:
        try:
            age = store.last_event_age()
        except psycopg.Error:
            raise HTTPException(status_code=503, detail="Ingest database unavailable") from None
        samples = [] if age is None else [Sample("ingest_last_event_age_seconds", age)]
        if gateway_origin is not None:
            running = follower is not None and not follower.done()
            samples.append(Sample("task_running", running, {"task": "gateway_follower"}))
        return exposition(samples)

    @app.get("/v1/events")
    def events(
        authorization: Annotated[str, Header()] = "",
        after: Annotated[int, Query(ge=0, le=9223372036854775807)] = 0,
        limit: Annotated[int, Query(ge=1, le=1000)] = 100,
    ) -> list[dict[str, Any]]:
        authorize(authorization)
        try:
            return store.events(after, limit)
        except psycopg.Error:
            raise HTTPException(status_code=503, detail="Ingest database unavailable") from None

    @app.get("/v1/conversations/{conversation}/messages")
    def messages(
        conversation: UUID,
        authorization: Annotated[str, Header()] = "",
        limit: Annotated[int, Query(ge=1, le=1000)] = 100,
    ) -> list[dict[str, Any]]:
        authorize(authorization)
        try:
            results = store.messages(conversation, limit)
        except (psycopg.Error, InvalidProtectedField):
            raise HTTPException(status_code=503, detail="Messages unavailable") from None
        if results is None:
            raise HTTPException(status_code=404, detail="Conversation not available")
        return results

    @app.get("/v1/conversations/{conversation}/policy")
    def conversation_policy(
        conversation: UUID,
        authorization: Annotated[str, Header()] = "",
    ) -> dict[str, Any]:
        authorize(authorization)
        try:
            policy = store.conversation_policy(conversation)
        except psycopg.Error:
            raise HTTPException(status_code=503, detail="Conversation policy unavailable") from None
        if policy is None:
            raise HTTPException(status_code=404, detail="Conversation not available")
        return policy

    @app.get("/v1/conversations/{conversation}/window")
    def extraction_window(
        conversation: UUID,
        ids: Annotated[list[UUID], Query(min_length=1, max_length=30)],
        authorization: Annotated[str, Header()] = "",
    ) -> dict[str, Any] | None:
        authorize(authorization)
        try:
            snapshot = store.extraction_window(conversation, ids)
        except (psycopg.Error, InvalidProtectedField):
            raise HTTPException(status_code=503, detail="Extraction window unavailable") from None
        except ValueError:
            raise HTTPException(status_code=422, detail="Message IDs must be distinct") from None
        return snapshot

    return app


def bridge_from_env(
    database: str, protector: FieldProtector, owner: UUID
) -> Callable[[], Coroutine[None, None, None]] | None:
    """The Matrix bridge adapter, or None unless the owner turned it on."""
    flag = os.environ.get("RELANCE_MATRIX_BRIDGE", "")
    if flag not in ("", "false", "true"):
        raise ValueError("RELANCE_MATRIX_BRIDGE must be true or false")
    if flag != "true":
        return None
    reader = MatrixReader(
        os.environ["RELANCE_MATRIX_ORIGIN"],
        Path(os.environ["RELANCE_MATRIX_TOKEN_FILE"]).read_text().strip(),
    )
    bridged = MatrixStore(
        database,
        protector,
        owner,
        user_ids(os.environ["RELANCE_MATRIX_SELF"]),
        user_ids(os.environ["RELANCE_MATRIX_BOTS"]),
    )
    return lambda: follow_rooms(reader, bridged)


def from_env() -> FastAPI:
    database = os.environ["DATABASE_URL"]
    protector = FieldProtector.from_file(Path(os.environ["RELANCE_FIELD_KEY_FILE"]))
    owner = UUID(os.environ["RELANCE_SIGNAL_OWNER_ACI"])
    store = IngestStore(database, protector, owner)
    return create_app(
        store,
        Path(os.environ["RELANCE_INGEST_READ_TOKEN_FILE"]).read_text().strip(),
        gateway_origin=os.environ["RELANCE_GATEWAY_ORIGIN"],
        gateway_token=Path(os.environ["RELANCE_GATEWAY_INGEST_TOKEN_FILE"]).read_text().strip(),
        bridge=bridge_from_env(database, protector, owner),
    )
