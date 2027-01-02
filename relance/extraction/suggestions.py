"""Write the messages the owner asked for with `write N` or "Suggest a message".

The answer is only ever a text for the owner's Note to Self. Loaded only where drafts are.
"""

import asyncio
import logging
import re
from dataclasses import dataclass, field
from typing import Protocol
from uuid import UUID

import psycopg
from psycopg.rows import class_row

from relance.db.limits import LIMITS
from relance.logs import log_event

from .budget import DEFAULT_CALLS, BudgetSpent, CallBudget
from .drafts import checked
from .reader import IngestReader

logger = logging.getLogger(__name__)
MAX_SUGGESTION = 400
MAX_SENTENCES = 3
MAX_MESSAGE_TEXT = 600
# Silence after which a message that answers nothing is a check-in.
LONG_GAP_DAYS = 30
# Text shaped like a command to Relance.
COMMAND = re.compile(
    r"\s*(?:relance\b|(?:done|snooze|why|approve|reject|draft|write|skip|later|key|important"
    r"|casual|talked)\s+\d+\b|(?:note|find|who|ignore)\s)",
    re.I,
)
SENTENCE_END = re.compile(r"(?<=[.!?])\s+|(?<=[。！？])")


@dataclass(frozen=True)
class Request:
    id: UUID
    conversation_id: UUID
    sources: list[UUID]
    reply_owed: bool
    quiet_days: int
    met: str = field(repr=False)
    they_help: str = field(repr=False)
    i_help: str = field(repr=False)


class SuggestionModel(Protocol):
    async def suggest(self, facts: dict[str, object]) -> object: ...


def situation(request: Request) -> str:
    if request.reply_owed:
        return "reply_owed"
    return "check_in" if request.quiet_days >= LONG_GAP_DAYS else "follow_up"


def opener(request: Request) -> str:
    """A plain honest opener for when there is nothing to go on. No model writes it."""
    return {
        "reply_owed": "Hi, sorry for the slow reply. How are you doing?",
        "check_in": "Hi, it has been a while. How are you doing?",
        "follow_up": "Hi, how are you doing?",
    }[situation(request)]


def tidy(reply: object) -> str | None:
    """At most three sentences on one line, or None if there is nothing fit to show."""
    text = checked(reply)
    if text is None:
        return None
    text = " ".join(text.split())
    if len(text) > 1 and (text[0], text[-1]) in {('"', '"'), ("“", "”"), ("«", "»")}:
        text = text[1:-1].strip()
    if not text or COMMAND.match(text):
        return None
    sentences = [part for part in SENTENCE_END.split(text) if part]
    # Too long is refused, not cut: half a sentence is no message.
    while len(sentences) > 1 and (
        len(sentences) > MAX_SENTENCES or len(" ".join(sentences)) > MAX_SUGGESTION
    ):
        sentences.pop()
    text = " ".join(sentences)
    return text if len(text) <= MAX_SUGGESTION else None


class Suggester:
    def __init__(
        self, url: str, ingest: IngestReader, model: SuggestionModel, *, calls: int = DEFAULT_CALLS
    ) -> None:
        self._url = url
        self._budget = CallBudget(url, calls)
        self._ingest = ingest
        self._model = model

    async def run(self) -> int:
        """Answer the oldest waiting request. A failure answers it too, without a suggestion.

        One at a time: a model call can take minutes, and `draft N` requests expire. The job runs
        drafts before the next one, and requests that expired meanwhile are no longer returned.
        """
        requests = (await asyncio.to_thread(self._waiting))[:1]
        for request in requests:
            try:
                reply = await self._write(request)
            except BudgetSpent:
                await asyncio.to_thread(self._refuse, request.id)
                continue
            except Exception as error:
                log_event(logger, logging.WARNING, "draft_failed", error=type(error))
                reply = None
            # The database checks the chat, its messages and the person again before it stores this.
            await asyncio.to_thread(self._finish, request.id, reply)
        return len(requests)

    def _waiting(self) -> list[Request]:
        with psycopg.connect(self._url, row_factory=class_row(Request), **LIMITS) as connection:
            return connection.execute("SELECT * FROM relay.waiting_suggestions()").fetchall()

    async def _write(self, request: Request) -> str | None:
        messages: list[dict[str, str]] = []
        if request.sources:
            wanted = set(request.sources)
            snapshot = await self._ingest.snapshot(request.conversation_id, wanted)
            if snapshot is None:
                return None
            messages = [
                {
                    "from": "me" if message.from_me else "them",
                    "text": message.text[:MAX_MESSAGE_TEXT],
                }
                for message in snapshot.messages
                if message.id in wanted and message.text is not None
            ]
        about = {
            name: value
            for name, value in (
                ("how_we_met", request.met),
                ("how_they_could_help_me", request.they_help),
                ("how_i_could_help_them", request.i_help),
            )
            if value.strip()
        }
        if not messages and not about:
            return opener(request)
        await asyncio.to_thread(self._budget.take)
        return tidy(
            await self._model.suggest(
                {"situation": situation(request), "my_notes": about, "messages": messages}
            )
        )

    def _refuse(self, request: UUID) -> None:
        with psycopg.connect(self._url, **LIMITS) as connection:
            connection.execute("SELECT relay.refuse_suggestion(%s)", (request,))

    def _finish(self, request: UUID, reply: str | None) -> None:
        with psycopg.connect(self._url, **LIMITS) as connection:
            connection.isolation_level = psycopg.IsolationLevel.READ_COMMITTED
            connection.execute("SELECT relay.finish_suggestion(%s, %s)", (request, reply))


def simulated(url: str, ingest: IngestReader, *, calls: int = DEFAULT_CALLS) -> Suggester:
    from .fake import FakeLLM

    return Suggester(url, ingest, FakeLLM(), calls=calls)


def local(url: str, ingest: IngestReader, model: str, *, calls: int = DEFAULT_CALLS) -> Suggester:
    from .local import local_provider

    return Suggester(url, ingest, local_provider(model), calls=calls)
