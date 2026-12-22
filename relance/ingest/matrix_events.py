"""Reduce one Matrix room event to the little that Relance keeps of it.

Formatted bodies, file names, media links and quoted text are dropped here.
"""

import re
from collections.abc import Set
from dataclasses import dataclass, field

from .message_types import Json, MessageKind

MAX_TS = 253402300799999
MAX_ID = 255
EVENT_ID = re.compile(r"\$[!-~]+\Z")
USER_ID = re.compile(r"@[!-9;-~]*:[!-~]+\Z")
# The reason mautrix bridges give when their bot redacts a message whose timer ran out. Read from
# the source of mautrix/go (bridgev2), not observed on a live bridge.
TIMER_REASON = "Message disappeared"
# The quote that older clients put above a reply. It may repeat a message that was since deleted.
REPLY_FALLBACK = re.compile(r"> (\* )?<@")


@dataclass(frozen=True)
class Message:
    event_id: str
    sender: str
    stamp: int
    kind: MessageKind
    body: str = field(repr=False)
    reply_to: str | None = None
    mentions_me: bool = False


@dataclass(frozen=True)
class Edit:
    event_id: str
    sender: str
    stamp: int
    target: str
    kind: MessageKind
    body: str = field(repr=False)


@dataclass(frozen=True)
class Redaction:
    target: str


Event = Message | Edit | Redaction


def mapping(value: object) -> Json:
    return value if isinstance(value, dict) else {}


def identifier(value: object, shape: re.Pattern[str]) -> str | None:
    if isinstance(value, str) and len(value) <= MAX_ID and shape.match(value):
        return value
    return None


def _text(value: object) -> str:
    if not isinstance(value, str):
        return ""
    body = value.encode("utf-8", "replace").decode("utf-8")
    if REPLY_FALLBACK.match(body):
        lines = body.split("\n")
        while lines and lines[0].startswith(">"):
            del lines[0]
        body = "\n".join(lines[1:] if lines and not lines[0] else lines)
    return body


def _content(content: Json) -> tuple[MessageKind, str] | None:
    """Return the kind and body. Notices come from the bridge itself and are left out."""
    kind = content.get("msgtype")
    body = _text(content.get("body"))
    if kind in ("m.text", "m.emote"):
        return ("text", body) if body else None
    if kind == "m.location":
        return "text", "[location]"
    if kind == "m.audio" and "org.matrix.msc3245.voice" in content:
        return "voice_note", "[voice note]"
    if kind in ("m.image", "m.file", "m.video", "m.audio"):
        # With a separate `filename`, the body is a caption. Without one it is the file name.
        name = content.get("filename")
        caption = body if isinstance(name, str) and body != _text(name) else ""
        return "attachment", caption or "[attachment]"
    return None


def _timer(redaction: Json, bots: Set[str]) -> bool:
    """Disappearing messages are kept (invariant 5). Only a bridge bot can say a timer ran out."""
    sender = identifier(redaction.get("sender"), USER_ID)
    return sender in bots and mapping(redaction.get("content")).get("reason") == TIMER_REASON


def parse(value: object, own: Set[str], bots: Set[str]) -> Event | None:
    """Read one timeline event. `own` holds the owner's Matrix user IDs, `bots` the bridge's."""
    event = mapping(value)
    event_id = identifier(event.get("event_id"), EVENT_ID)
    content = mapping(event.get("content"))
    # A redacted event arrives emptied. Unless a timer did it, whatever was stored has to go.
    because = mapping(event.get("unsigned")).get("redacted_because")
    if because is not None:
        timer = _timer(mapping(because), bots)
        return None if event_id is None or timer else Redaction(event_id)
    kind = event.get("type")
    if kind == "m.room.redaction":
        if _timer(event, bots):
            return None
        target = identifier(content.get("redacts", event.get("redacts")), EVENT_ID)
        return None if target is None else Redaction(target)
    sender = identifier(event.get("sender"), USER_ID)
    stamp = event.get("origin_server_ts")
    if event_id is None or sender is None or type(stamp) is not int or not 0 < stamp <= MAX_TS:
        return None
    if "state_key" in event:
        return None
    if kind == "m.sticker":
        return Message(event_id, sender, stamp, "sticker", "[sticker]")
    if kind != "m.room.message":
        return None
    relation = mapping(content.get("m.relates_to"))
    if relation.get("rel_type") == "m.replace":
        target = identifier(relation.get("event_id"), EVENT_ID)
        replaced = _content(mapping(content.get("m.new_content")))
        if target is None or replaced is None:
            return None
        return Edit(event_id, sender, stamp, target, *replaced)
    found = _content(content)
    if found is None:
        return None
    mentioned = mapping(content.get("m.mentions")).get("user_ids")
    return Message(
        event_id,
        sender,
        stamp,
        *found,
        reply_to=identifier(mapping(relation.get("m.in_reply_to")).get("event_id"), EVENT_ID),
        mentions_me=isinstance(mentioned, list)
        and any(isinstance(user, str) and user in own for user in mentioned),
    )
