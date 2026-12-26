"""Content-free ntfy notices: link and restart alerts, and the optional highlight ping.

The topic URL is a secret, so it is never logged.
"""

import asyncio
import logging
import time
from urllib.parse import urlsplit

import httpx2

logger = logging.getLogger(__name__)
ALERT = "Relance: check Signal link"
INTERRUPTED = "Relance: intake interrupted, check Signal"
PING = "Relance: new highlight"
PUBLISH_WITHIN = 3.0
RESTART_SLOT = 3600  # At most one restart alert each time the clock enters a new hour.
# The structured log writes the event, not the message.
FAILURES = {
    "Signal link alert delivery failed": "link_alert_failed",
    "Restart alert delivery failed": "restart_alert_failed",
    "Highlight ping delivery failed": "highlight_ping_failed",
}

# httpx2 logs every request URL at INFO.
for name in ("httpx2", "httpcore2"):
    logging.getLogger(name).setLevel(logging.WARNING)


async def publish(endpoint: str, text: str, failed: str) -> None:
    """Post a fixed text to the topic once. A failure is logged as `failed` and nothing else."""
    try:
        # The client's timeout is per read and write, so the whole attempt is bounded too.
        async with (
            asyncio.timeout(PUBLISH_WITHIN),
            httpx2.AsyncClient(timeout=PUBLISH_WITHIN, trust_env=False) as client,
        ):
            response = await client.post(endpoint, content=text.encode())
            response.raise_for_status()
    except Exception:  # Some errors are not HTTPError, and their text may hold the URL.
        event = FAILURES.get(failed, "ntfy_publish_failed")
        logger.warning(failed, extra={"event": event})


class LinkHealth:
    def __init__(self, silence_seconds: float, endpoint: str = "") -> None:
        if not 0 < silence_seconds <= 604800:
            raise ValueError("Invalid Signal silence interval")
        url = urlsplit(endpoint)
        if endpoint and (url.scheme != "https" or not url.hostname or url.username is not None):
            raise ValueError("Use an HTTPS ntfy topic URL")
        self.silence_seconds = silence_seconds
        self._endpoint = endpoint
        self._incident = False

    def received(self) -> None:
        self._incident = False

    async def unavailable(self) -> bool:
        """Raise the alert, unless one was raised since the last message. True if it was tried."""
        if not self._endpoint or self._incident:
            return False
        self._incident = True
        await publish(self._endpoint, ALERT, "Signal link alert delivery failed")
        return True


class RestartNotice:
    """Tells the owner that messages on their way may be lost, once an hour at most.

    The gateway keeps nothing on disk, so a new process cannot know what the last one sent.
    The clock is what they share: a notice waits for the next full hour, and only the process
    that is running then sends it. Restarting any number of times before that sends nothing.
    """

    def __init__(self, endpoint: str) -> None:
        self._endpoint = endpoint
        self._due = asyncio.Event()
        self._due.set()  # Starting is itself a restart: what the last process held is gone.

    def interrupted(self) -> None:
        self._due.set()

    async def run(self) -> None:
        while True:
            await self._due.wait()
            slot = time.time() // RESTART_SLOT
            while time.time() // RESTART_SLOT == slot:  # A sleep may end a little early.
                await asyncio.sleep(RESTART_SLOT - time.time() % RESTART_SLOT)
            self._due.clear()  # First, so an interruption while this is sent counts for the next.
            await publish(self._endpoint, INTERRUPTED, "Restart alert delivery failed")
