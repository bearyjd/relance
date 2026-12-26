"""Private HTTP interface for the Signal gateway."""

import asyncio
import json
import logging
import os
import secrets
from collections import deque
from collections.abc import AsyncGenerator, Callable
from contextlib import aclosing, asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from uuid import UUID

from anyio import create_task_group, move_on_after
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import PlainTextResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.requests import ClientDisconnect
from starlette.types import Receive, Scope, Send

from relance.json_wire import decode_wire
from relance.logs import log_event
from relance.metrics import Sample, exposition

from .link_health import PING, LinkHealth, RestartNotice, publish
from .signal import (
    LINK_STATES,
    MAX_TEXT,
    NOT_SENT,
    TIMEOUT,
    Json,
    SignalAdapter,
    SignalNotReached,
    SignalNotSubscribed,
    SignalUnavailable,
    Stream,
)

logger = logging.getLogger(__name__)

MAX_BODY = 64 * 1024
MAX_HELD = 64  # Self frames kept in memory until the relay reads them.


@dataclass(frozen=True)
class GatewayTokens:
    ingest: str = field(repr=False)
    self_stream: str = field(repr=False)
    send: str = field(repr=False)
    discovery: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        tokens = [self.ingest, self.self_stream, self.send]
        if self.discovery is not None:
            tokens.append(self.discovery)
        if any(
            len(token) < 32 or any(not 33 <= ord(char) <= 126 for char in token) for token in tokens
        ):
            raise ValueError(
                "Gateway tokens must be printable ASCII without spaces, 32 characters or more"
            )
        if len(set(tokens)) != len(tokens):
            raise ValueError("Gateway tokens must be distinct")


class GatewayStream(StreamingResponse):
    def __init__(
        self,
        frames: AsyncGenerator[bytes, None],
        release: Callable[[], None],
    ) -> None:
        super().__init__(
            frames, media_type="application/x-ndjson", headers={"Cache-Control": "no-store"}
        )
        self.frames = frames
        self.release = release

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        write_disconnect = False
        try:
            async with create_task_group() as group:

                async def stream() -> None:
                    nonlocal write_disconnect
                    try:
                        await self.stream_response(send)
                    except OSError:
                        write_disconnect = True
                    finally:
                        group.cancel_scope.cancel()

                group.start_soon(stream)
                await self.listen_for_disconnect(receive)
                group.cancel_scope.cancel()
            if write_disconnect:
                raise ClientDisconnect
        finally:
            try:
                with move_on_after(TIMEOUT + 1, shield=True):
                    await self.frames.aclose()
            finally:
                self.release()


class SelfMessage(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    text: str = Field(min_length=1, max_length=MAX_TEXT)


def require_token(request: Request, expected: str) -> None:
    auth = request.headers.get("authorization", "")
    if not secrets.compare_digest(auth.encode("utf-8"), f"Bearer {expected}".encode()):
        raise HTTPException(status_code=401, detail="Unauthorized")


async def parse_body(request: Request) -> SelfMessage:
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_BODY:
            raise HTTPException(status_code=413, detail="Request too large")
        body.extend(chunk)
    try:
        return SelfMessage.model_validate(decode_wire(body))
    except (ValidationError, ValueError, RecursionError):
        raise HTTPException(status_code=422, detail="Expected a self-message text") from None


def create_app(
    adapter: SignalAdapter,
    tokens: GatewayTokens,
    link_health: LinkHealth | None = None,
    *,
    verify_owner_on_startup: bool = False,
    ping_topic: str = "",
    restart_topic: str = "",
) -> FastAPI:
    restarts = RestartNotice(restart_topic) if restart_topic else None

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncGenerator[None, None]:
        if verify_owner_on_startup:
            try:
                await adapter.verify_owner()
            except SignalUnavailable as error:
                # The server reports a failed startup only as text, which is never written.
                log_event(logger, logging.ERROR, "signal_owner_unverified", error=type(error))
                raise
        # A task of its own, so neither the wait nor the ntfy server holds up a message.
        notices = asyncio.create_task(restarts.run()) if restarts is not None else None
        try:
            yield
        finally:
            if notices is not None:
                notices.cancel()
                await asyncio.gather(notices, return_exceptions=True)

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    ingest_open = False
    self_open = False
    # Signal delivers its backlog as soon as ingest subscribes, often before the relay is back.
    self_held: deque[bytes] = deque()
    self_ended = False
    self_wake = asyncio.Event()

    def hold(frame: bytes) -> None:
        if len(self_held) == MAX_HELD:
            self_held.popleft()
            log_event(logger, logging.WARNING, "self_message_dropped")
        self_held.append(frame)
        self_wake.set()

    # States only, so neither route takes a token. Neither is published outside the stack.
    @app.get("/healthz")
    async def health() -> dict[str, str]:
        state = adapter.link
        return {"status": "ok" if state == "up" else "degraded", "link": state}

    @app.get("/metrics")
    async def metrics() -> PlainTextResponse:
        state = adapter.link
        return exposition(
            Sample("signal_link", name == state, {"state": name}) for name in LINK_STATES
        )

    @app.post("/self-message")
    async def send_self(request: Request) -> dict[str, int]:
        require_token(request, tokens.send)
        payload = await parse_body(request)
        try:
            return {"timestamp": await adapter.send_self(payload.text)}
        except SignalNotReached:
            raise HTTPException(503, "Signal unavailable", headers={NOT_SENT: "true"}) from None
        except SignalUnavailable:
            raise HTTPException(status_code=503, detail="Signal unavailable") from None

    @app.post("/ping", status_code=204)
    async def ping(request: Request) -> None:
        """Tell the owner's ntfy topic that a highlight is waiting. Takes no input."""
        require_token(request, tokens.send)
        if ping_topic:
            await publish(ping_topic, PING, "Highlight ping delivery failed")

    @app.get("/conversations")
    async def conversations(request: Request, response: Response) -> list[Json]:
        require_token(request, tokens.discovery or tokens.ingest)
        response.headers["Cache-Control"] = "no-store"
        try:
            return await adapter.list_conversations()
        except SignalUnavailable:
            raise HTTPException(status_code=503, detail="Signal unavailable") from None

    def release_ingest() -> None:
        nonlocal ingest_open, self_ended
        ingest_open = False
        self_ended = True
        self_wake.set()

    async def link_lost(*, subscribed: bool) -> None:
        told = False
        try:
            if link_health is not None:
                told = await link_health.unavailable()
        finally:  # The reader may leave during the alert, which then may not have been sent.
            # An earlier link alert, such as one for silence, hides this one. What signal-cli had
            # not handed over is gone all the same. Without a subscription nothing was on its way.
            if restarts is not None and subscribed and not told:
                restarts.interrupted()

    async def ingest_frames() -> AsyncGenerator[bytes, None]:
        try:
            async with aclosing(adapter.events()) as events:
                while True:
                    try:
                        if link_health is None:
                            destination, envelope = await anext(events)
                        else:
                            pending = asyncio.create_task(anext(events))
                            try:
                                done, _ = await asyncio.wait(
                                    {pending}, timeout=link_health.silence_seconds
                                )
                                if not done:
                                    await link_health.unavailable()
                                destination, envelope = await pending
                            finally:
                                if not pending.done():
                                    pending.cancel()
                                    await asyncio.gather(pending, return_exceptions=True)
                    except StopAsyncIteration:
                        await link_lost(subscribed=True)
                        return
                    if link_health is not None:
                        link_health.received()
                    frame = (
                        json.dumps(envelope, ensure_ascii=True, allow_nan=False) + "\n"
                    ).encode("ascii")
                    if destination == "ingest":
                        yield frame
                    else:
                        hold(frame)
        except (SignalUnavailable, TimeoutError) as error:
            log_event(logger, logging.INFO, "signal_stream_ended", error=type(error))
            never = isinstance(error, (SignalNotReached, SignalNotSubscribed))
            await link_lost(subscribed=not never)
            return
        except BaseException:
            # The reader left, so ingest stopped or lost its database, or the stream broke here.
            # What was not stored is gone.
            if restarts is not None:
                restarts.interrupted()
            raise

    async def self_frames() -> AsyncGenerator[bytes, None]:
        while True:
            while self_held:
                yield self_held.popleft()
            if self_ended:
                return
            self_wake.clear()
            await self_wake.wait()

    def release_self() -> None:
        nonlocal self_open
        self_open = False

    @app.get("/events/{stream}")
    async def events(stream: Stream, request: Request) -> StreamingResponse:
        nonlocal ingest_open, self_open, self_ended
        require_token(request, tokens.ingest if stream == "ingest" else tokens.self_stream)
        if stream == "ingest":
            if ingest_open:
                raise HTTPException(status_code=409, detail="Stream already in use")
            ingest_open = True
            return GatewayStream(ingest_frames(), release_ingest)
        if self_open:
            raise HTTPException(status_code=409, detail="Stream already in use")
        self_open, self_ended = True, False
        return GatewayStream(self_frames(), release_self)

    return app


def from_env() -> FastAPI:
    """ASGI factory for the private socket-mounted gateway service."""
    mode = os.environ.get("RELANCE_DEPLOY_MODE", "simulator")
    if mode not in {"simulator", "live"}:
        raise ValueError("Invalid Signal gateway deployment mode")
    notify = os.environ.get("RELANCE_SIGNAL_NOTIFY_SELF", "false")
    if notify not in {"false", "true"}:
        raise ValueError("RELANCE_SIGNAL_NOTIFY_SELF must be true or false")
    pings = os.environ.get("RELANCE_NTFY_HIGHLIGHTS", "false")
    if pings not in {"false", "true"}:
        raise ValueError("RELANCE_NTFY_HIGHLIGHTS must be true or false")
    adapter = SignalAdapter(
        Path(os.environ["RELANCE_SIGNAL_SOCKET"]),
        UUID(os.environ["RELANCE_SIGNAL_OWNER_ACI"]),
        notify_self=notify == "true",
    )
    discovery_file = os.environ.get("RELANCE_GATEWAY_DISCOVERY_TOKEN_FILE")
    tokens = GatewayTokens(
        ingest=Path(os.environ["RELANCE_GATEWAY_INGEST_TOKEN_FILE"]).read_text().strip(),
        self_stream=Path(os.environ["RELANCE_GATEWAY_SELF_TOKEN_FILE"]).read_text().strip(),
        send=Path(os.environ["RELANCE_GATEWAY_SEND_TOKEN_FILE"]).read_text().strip(),
        discovery=Path(discovery_file).read_text().strip() if discovery_file else None,
    )
    topic = os.environ.get("RELANCE_NTFY_TOPIC_URL", "")
    health = LinkHealth(float(os.environ.get("RELANCE_SIGNAL_SILENCE_SECONDS", "86400")), topic)
    if pings == "true" and not topic:
        raise ValueError("RELANCE_NTFY_HIGHLIGHTS needs RELANCE_NTFY_TOPIC_URL")
    return create_app(
        adapter,
        tokens,
        health if topic else None,
        verify_owner_on_startup=mode == "live",
        ping_topic=topic if pings == "true" else "",
        restart_topic=topic,
    )
