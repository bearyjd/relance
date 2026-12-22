"""Deadline-bound handoff of a knowledge prompt to a transport."""

import asyncio
import inspect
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


class KnowledgeTransport(Protocol):
    async def submit(
        self, request: ExtractionInput, permit: SubmissionPermit, /
    ) -> Awaitable[object]:
        """Send through the permit, then return the pending response."""


async def settle(task: "asyncio.Future[Any]") -> None:
    """Cancel an unfinished response without trusting it to stop."""
    task.cancel()
    done, _ = await asyncio.wait({task}, timeout=CANCEL_GRACE_SECONDS)
    if done and not task.cancelled():
        task.exception()


def discard(pending: Awaitable[object]) -> None:
    """Dispose of a response that nobody will read."""
    if inspect.iscoroutine(pending):
        pending.close()
    elif isinstance(pending, asyncio.Future):
        pending.cancel()


_abandoned: set["asyncio.Future[Awaitable[object]]"] = set()


def abandon(submission: "asyncio.Future[Awaitable[object]]") -> None:
    """Cancel a submission without waiting, and dispose of anything it returns later."""

    def finished(task: "asyncio.Future[Awaitable[object]]") -> None:
        _abandoned.discard(task)
        if not task.cancelled() and task.exception() is None:
            discard(task.result())

    _abandoned.add(submission)
    submission.add_done_callback(finished)
    submission.cancel()
