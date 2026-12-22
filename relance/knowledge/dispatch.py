"""Deadline-bound handoff of a knowledge prompt to a transport."""

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any, Protocol

from relance.extraction.provider import ExtractionInput

CANCEL_GRACE_SECONDS = 15


class SubmissionRefused(RuntimeError):
    """The transport tried to send outside its permit, or never used it."""


class SubmissionPermit:
    """A single send that can be revoked.

    It refuses once closed, past its deadline, or when the caller no longer holds the lock.
    """

    def __init__(self, deadline: float, held: Callable[[], bool] = lambda: True) -> None:
        self.deadline = deadline
        self.sent_at = 0.0
        self.used = False
        self._held = held
        self._closed = False

    def send(self, write: Callable[[], None]) -> None:
        """Run a non-blocking write that hands the prompt off, if it is still allowed."""
        now = asyncio.get_running_loop().time()
        if self._closed or self.used or now >= self.deadline or not self._held():
            raise SubmissionRefused("The submission permit is no longer valid")
        self.used, self.sent_at = True, now
        write()

    def close(self) -> None:
        self._closed = True


class PendingResponse(Protocol):
    """A response that has not started to be read."""

    def receive(self) -> Awaitable[object]:
        """Start reading. Called at most once, after the lock is released."""

    def close(self) -> None:
        """Release the transport's resources. Must be idempotent and must not block."""


class Deferred:
    """A pending response backed by a call that starts nothing until received."""

    def __init__(self, receive: Callable[[], Awaitable[object]]) -> None:
        self._receive = receive
        self.closed = False

    def receive(self) -> Awaitable[object]:
        return self._receive()

    def close(self) -> None:
        self.closed = True


class KnowledgeTransport(Protocol):
    async def submit(
        self, request: ExtractionInput, permit: SubmissionPermit, /
    ) -> PendingResponse:
        """Send through the permit, then return without starting to read the response."""


async def settle(task: "asyncio.Future[Any]") -> None:
    """Cancel an unfinished response without trusting it to stop."""
    task.cancel()
    # Register first: the caller can be cancelled again during the wait.
    _retain(task, _consume)
    await asyncio.wait({task}, timeout=CANCEL_GRACE_SECONDS)


async def release(
    pending: "PendingResponse | None", response: "asyncio.Future[Any] | None"
) -> None:
    """Settle the response task and close its handle, even if the caller is cancelled."""
    try:
        if response is not None:
            await settle(response)
    finally:
        if pending is not None:
            pending.close()


_retained: set["asyncio.Future[Any]"] = set()


def _consume(task: "asyncio.Future[Any]") -> None:
    if not task.cancelled():
        task.exception()


def _retain(task: "asyncio.Future[Any]", finished: Callable[["asyncio.Future[Any]"], None]) -> None:
    """Keep a reference to cancelled work until its outcome has been consumed."""

    def done(completed: "asyncio.Future[Any]") -> None:
        _retained.discard(completed)
        finished(completed)

    _retained.add(task)
    task.add_done_callback(done)


def abandon(submission: "asyncio.Future[PendingResponse]") -> None:
    """Cancel a submission without waiting, and close anything it returns later."""

    def finished(task: "asyncio.Future[Any]") -> None:
        if not task.cancelled() and task.exception() is None:
            task.result().close()

    _retain(submission, finished)
    submission.cancel()
