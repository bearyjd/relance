"""Hold one WhatsApp export in memory while the owner answers questions about it.

The web process serves one owner from a single worker, so one slot is enough. The bytes are
never written to a file, and are dropped on import, on replacement or after a time limit.
"""

import asyncio
import re
import secrets
from dataclasses import dataclass, field
from uuid import UUID

HOLD_SECONDS = 600
BOUNDARY = re.compile(
    r"multipart/form-data; *boundary=(\"?)([0-9A-Za-z'()+_,./:=?-]{1,70})\1", re.IGNORECASE
)
NAME = re.compile(rb'^content-disposition: form-data; name="([a-z]+)"', re.I | re.M)


def multipart(content_type: str, body: bytes, fields: set[str]) -> dict[str, bytes]:
    """Read a browser's file form. The usual parsers spool large parts to a temporary file."""
    found = BOUNDARY.fullmatch(content_type.strip())
    if found is None:
        raise ValueError("Expected a file form")
    before, *parts = (b"\r\n" + body).split(b"\r\n--" + found[2].encode(), len(fields) + 1)
    if before or len(parts) != len(fields) + 1 or parts.pop().strip() != b"--":
        raise ValueError("Invalid form")
    values: dict[str, bytes] = {}
    for part in parts:
        headers, separator, value = part.partition(b"\r\n\r\n")
        name = NAME.search(headers)
        if not separator or name is None:
            raise ValueError("Invalid form")
        values[name[1].decode()] = value
    if values.keys() != fields:
        raise ValueError("Invalid form")
    return values


@dataclass(frozen=True)
class Upload:
    id: str
    session: str = field(repr=False)
    conversation: UUID
    data: bytes = field(repr=False)


class Uploads:
    """Used only from the event loop, so no lock is needed."""

    def __init__(self) -> None:
        self._held: Upload | None = None
        self._expiry: asyncio.TimerHandle | None = None

    def hold(self, session: str, conversation: UUID, data: bytes) -> Upload:
        self.clear()
        self._held = Upload(secrets.token_urlsafe(16), session, conversation, data)
        self._expiry = asyncio.get_running_loop().call_later(HOLD_SECONDS, self.clear)
        return self._held

    def get(self, session: str, conversation: UUID, identifier: str) -> Upload | None:
        held = self._held
        if held is None or (held.id, held.session, held.conversation) != (
            identifier,
            session,
            conversation,
        ):
            return None
        return held

    def clear(self) -> None:
        self._held = None
        if self._expiry is not None:
            self._expiry.cancel()
            self._expiry = None
