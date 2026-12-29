"""Normalize supported Signal data payloads without preserving unused content."""

import re
from dataclasses import dataclass
from typing import Any, Literal

from emoji import is_emoji

Json = dict[str, Any]
MessageKind = Literal["text", "attachment", "voice_note", "contact_card", "sticker", "poll"]
MAX_INT = 2_147_483_647
MAX_BIGINT = 9_223_372_036_854_775_807
MEDIA_TYPES = {
    "application/octet-stream",
    "application/pdf",
    "application/zip",
    "audio/aac",
    "audio/mp4",
    "audio/mpeg",
    "audio/ogg",
    "audio/wav",
    "image/gif",
    "image/heic",
    "image/jpeg",
    "image/png",
    "image/webp",
    "text/plain",
    "video/mp4",
    "video/quicktime",
    "video/webm",
}
MIME = re.compile(r"[a-z0-9!#$&^_.+-]{1,127}/[a-z0-9!#$&^_.+-]{1,127}")


@dataclass(frozen=True)
class Attachment:
    content_type: str
    size: int | None
    filename: str | None
    voice_note: bool


@dataclass(frozen=True)
class Content:
    kind: MessageKind
    body: str
    attachments: tuple[Attachment, ...] = ()


def integer(value: object, minimum: int, maximum: int) -> int | None:
    return value if type(value) is int and minimum <= value <= maximum else None


def caption(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def attachment_record(value: object) -> Attachment | None:
    if not isinstance(value, dict):
        return None
    value_type = caption(value.get("contentType"))
    if (
        value_type is None
        or not value_type.isascii()
        or any(ord(char) < 32 or ord(char) == 127 for char in value_type)
    ):
        return None
    media_type = value_type.partition(";")[0].strip().lower()
    if not MIME.fullmatch(media_type):
        return None
    return Attachment(
        content_type=media_type if media_type in MEDIA_TYPES else "application/octet-stream",
        size=integer(value.get("size"), 0, MAX_BIGINT),
        filename=caption(value.get("filename")),
        voice_note=value.get("isVoiceNote") is True,
    )


CONTROL_FLAGS = ("isExpirationUpdate", "isEndSession", "isProfileKeyUpdate")


LONG_TEXT = "text/x-signal-plain"


def without_long_text(attachments: Any) -> Any:
    """A long message carries its own text again as a file; the whole text is in `message`."""
    if not isinstance(attachments, list):
        return attachments
    return [
        row
        for row in attachments
        if not (isinstance(row, dict) and row.get("contentType") == LONG_TEXT)
    ]


def message_content(payload: Json) -> Content | None:
    """Drop ignored variants and pick a single body representation."""
    if payload.get("viewOnce", False) is not False:
        return None
    # signal-cli states these on every message; one that is true is a control message.
    if any(payload.get(flag, False) is not False for flag in CONTROL_FLAGS):
        return None
    group = payload.get("groupInfo")
    if isinstance(group, dict) and group.get("type") != "DELIVER":
        return None
    if payload.keys() - {
        "timestamp",
        "message",
        "expiresInSeconds",
        "viewOnce",
        "groupInfo",
        "quote",
        "mentions",
        "previews",
        "textStyles",
        "hasProfileKey",
        *CONTROL_FLAGS,
        "destination",
        "destinationNumber",
        "destinationUuid",
        "attachments",
        "contacts",
        "sticker",
        "pollCreate",
        # A reply to one of your stories. The story itself is not stored.
        "storyContext",
    }:
        return None
    raw_attachments = without_long_text(payload.get("attachments", []))
    contacts = payload.get("contacts", [])
    sticker = payload.get("sticker")
    poll = payload.get("pollCreate")
    if not isinstance(raw_attachments, list) or not isinstance(contacts, list):
        return None
    if sum((bool(raw_attachments), bool(contacts), sticker is not None, poll is not None)) > 1:
        return None

    body = caption(payload.get("message"))
    if raw_attachments:
        attachments = tuple(attachment_record(row) for row in raw_attachments)
        if any(record is None for record in attachments):
            return None
        records = tuple(record for record in attachments if record is not None)
        if any(record.voice_note for record in records):
            return Content("voice_note", "[voice note]", records)
        if body is None:
            body = next(
                (text for row in raw_attachments if (text := caption(row.get("caption")))), None
            )
        return Content("attachment", body or "[attachment]", records)
    if contacts:
        return Content("contact_card", "[contact card]")
    if isinstance(sticker, dict):
        return Content("sticker", "[sticker]")
    if isinstance(poll, dict):
        question = caption(poll.get("question"))
        options = poll.get("options")
        if (
            question is None
            or not isinstance(options, list)
            or not all(isinstance(option, str) and option for option in options)
        ):
            return None
        return Content("poll", "\n".join([question, *options]))
    if sticker is not None or poll is not None:
        return None
    return Content("text", body) if body else None


def edit_body(payload: Json) -> str | None:
    """Accept an explicit body change without attachment metadata changes."""
    body = payload.get("message")
    # Empty text is meaningful for an attachment caption.
    if not isinstance(body, str) or without_long_text(payload.get("attachments")):
        return None
    if message_content({**payload, "message": "text"}) != Content("text", "text"):
        return None
    return body


@dataclass(frozen=True)
class Deletion:
    target_timestamp: int
    target_author: str


@dataclass(frozen=True)
class Reaction:
    target_timestamp: int
    target_author: str
    emoji: str | None
    remove: bool


def message_action(
    payload: Json,
    *,
    author: str,
    group: bool,
) -> Deletion | Reaction | None:
    selected = payload.keys() & {"remoteDelete", "adminDelete", "reaction"}
    if len(selected) != 1 or payload.get("viewOnce", False) is not False:
        return None
    kind = next(iter(selected))
    data = payload.get(kind)
    if not isinstance(data, dict):
        return None
    if kind == "reaction":
        target_sent = integer(data.get("targetSentTimestamp"), 1, 253_402_300_799_999)
        target_author = caption(data.get("targetAuthorUuid"))
        emoji = data.get("emoji")
        remove = data.get("isRemove")
        if target_sent is None or target_author is None or type(remove) is not bool:
            return None
        if remove:
            return Reaction(target_sent, target_author, None, True)
        if not isinstance(emoji, str) or not is_emoji(emoji):
            return None
        return Reaction(target_sent, target_author, emoji, False)
    target = integer(data.get("targetTimestamp"), 1, 253_402_300_799_999)
    if target is None:
        return None
    if kind == "remoteDelete":
        return Deletion(target, author)
    target_author = caption(data.get("targetAuthorUuid"))
    return Deletion(target, target_author) if group and target_author else None
