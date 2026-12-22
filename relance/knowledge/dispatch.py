"""Deadline-bound handoff of a knowledge prompt to a transport."""

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any, Protocol

from relance.extraction.provider import ExtractionInput

CANCEL_GRACE_SECONDS = 15


class SubmissionRefused(RuntimeError):
    """The transport tried to send outside its permit, or never used it."""


class SubmissionPermit:
    """A single send that can be revoked. It refuses once closed or past its deadline."""

    def __init__(self, deadline: float) -> None:
        self.deadline = deadline
        self.used = False
        self._closed = False

    def send(self, write: Callable[[], None]) -> None:
        """Run a non-blocking write that hands the prompt off, if it is still allowed."""
        if self._closed or self.used or asyncio.get_running_loop().time() >= self.deadline:
            raise SubmissionRefused("The submission permit is no longer valid")
        self.used = True
        write()

    def close(self) -> None:
        self._closed = True


class KnowledgeTransport(Protocol):
    async def submit(
        self, request: ExtractionInput, permit: SubmissionPermit, /
    ) -> Awaitable[object]:
        """Send through the permit, then return the pending response."""


async def settle(task: "asyncio.Future[Any]") -> None:
    """Cancel abandoned transport work without trusting it to stop."""
    task.cancel()
    done, _ = await asyncio.wait({task}, timeout=CANCEL_GRACE_SECONDS)
    if done and not task.cancelled():
        task.exception()
