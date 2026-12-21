"""Derive an allowlist lookup from Signal metadata without copying message text."""

from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID

Json = dict[str, Any]
ConversationType = Literal["direct", "group"]


@dataclass(frozen=True)
class Address:
    external_id: str
    conversation_type: ConversationType
    author_aci: str
    from_me: bool


def aci(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = str(UUID(value))
    except ValueError:
        return None
    return parsed if parsed == value else None


def message_address(envelope: Json, owner: str) -> tuple[Address, Json] | None:
    source = aci(envelope.get("sourceUuid"))
    if source is None:
        return None
    from_me = source == owner
    if "syncMessage" in envelope:
        sync = envelope["syncMessage"]
        if not from_me or not isinstance(sync, dict):
            return None
        payload = sync.get("sentMessage")
        if not isinstance(payload, dict):
            return None
        other = aci(payload.get("destinationUuid"))
        if other == owner:
            return None
    else:
        if from_me:
            return None  # Direct owner messages belong to the gateway self stream.
        payload = envelope.get("dataMessage")
        if not isinstance(payload, dict):
            return None
        other = source
    if "groupInfo" in payload:
        group = payload["groupInfo"]
        if not isinstance(group, dict):
            return None
        identifier = group.get("groupId")
        if not isinstance(identifier, str) or not identifier or len(identifier) > 100:
            return None
        return Address(identifier, "group", source, from_me), payload
    if other is None:
        return None
    return Address(other, "direct", source, from_me), payload
