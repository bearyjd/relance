"""Write the replies the owner asked for with `draft N`.

Like extraction, this loop holds no lock while the model runs, so a provider that sends text
off this computer cannot be put behind it.
"""

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol
from uuid import UUID

import psycopg
from psycopg.rows import class_row

from relance.db.limits import LIMITS
from relance.logs import log_event

from .budget import DEFAULT_CALLS, BudgetSpent, CallBudget
from .reader import IngestReader

logger = logging.getLogger(__name__)
MAX_REPLY = 1000


@dataclass(frozen=True)
class Request:
    id: UUID
    conversation_id: UUID
    kind: str
    sources: list[UUID]


class ReplyModel(Protocol):
    async def draft(self, kind: str, texts: list[str]) -> object: ...


def checked(reply: object) -> str | None:
    """Return model output as text that can be stored, or None if there is none."""
    if not isinstance(reply, str):
        return None
    shown = "".join(char for char in reply if char.isprintable() or char == "\n")
    return shown.strip()[:MAX_REPLY].strip() or None


class Drafter:
    def __init__(
        self, url: str, ingest: IngestReader, model: ReplyModel, *, calls: int = DEFAULT_CALLS
    ) -> None:
        self._url = url
        self._budget = CallBudget(url, calls)
        self._ingest = ingest
        self._model = model

    async def run(self, _: datetime) -> int:
        """Answer every waiting request once. A failure answers it too, without a draft."""
        requests = await asyncio.to_thread(self._waiting)
        for request in requests:
            try:
                reply = await self._write(request)
            except BudgetSpent:
                await asyncio.to_thread(self._refuse, request.id)
                continue
            except Exception as error:
                log_event(logger, logging.WARNING, "draft_failed", error=type(error))
                reply = None
            # The database checks the item, its messages and consent again before it stores this.
            await asyncio.to_thread(self._finish, request.id, reply)
        return len(requests)

    def _waiting(self) -> list[Request]:
        with psycopg.connect(self._url, row_factory=class_row(Request), **LIMITS) as connection:
            return connection.execute("SELECT * FROM relay.waiting_drafts()").fetchall()

    async def _write(self, request: Request) -> str | None:
        snapshot = await self._ingest.snapshot(request.conversation_id, set(request.sources))
        if snapshot is None:
            return None
        # Only the messages the item cites: a change to any of them makes the draft invalid,
        # which would not hold for the others in the snapshot.
        texts = [message.text for message in snapshot.messages if message.id in request.sources]
        cited = [text for text in texts if text is not None]
        if len(cited) != len(request.sources):
            return None
        await asyncio.to_thread(self._budget.take)
        return checked(await self._model.draft(request.kind, cited))

    def _refuse(self, request: UUID) -> None:
        with psycopg.connect(self._url, **LIMITS) as connection:
            connection.execute("SELECT relay.refuse_draft(%s)", (request,))

    def _finish(self, request: UUID, reply: str | None) -> None:
        with psycopg.connect(self._url, **LIMITS) as connection:
            connection.isolation_level = psycopg.IsolationLevel.READ_COMMITTED
            connection.execute("SELECT relay.finish_draft(%s, %s)", (request, reply))


def simulated(url: str, ingest: IngestReader, *, calls: int = DEFAULT_CALLS) -> Drafter:
    from .fake import FakeLLM

    return Drafter(url, ingest, FakeLLM(), calls=calls)


def local(url: str, ingest: IngestReader, model: str, *, calls: int = DEFAULT_CALLS) -> Drafter:
    from .local import local_provider

    return Drafter(url, ingest, local_provider(model), calls=calls)
