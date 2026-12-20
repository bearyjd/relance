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


def message_address(envelope: Json, owner: str) -> tuple[Address, Json, int | None] | None:
    source = aci(envelope.get("sourceUuid"))
    if source is None or len(envelope.keys() & {"syncMessage", "dataMessage", "editMessage"}) != 1:
        return None
    from_me = source == owner
    synced = "syncMessage" in envelope
    if synced:
        sync = envelope["syncMessage"]
        if not from_me or not isinstance(sync, dict) or set(sync) != {"sentMessage"}:
            return None
        sent = sync.get("sentMessage")
        if not isinstance(sent, dict):
            return None
        other = aci(sent.get("destinationUuid"))
        if other == owner:
            return None
        carrier = sent
    else:
        carrier = envelope
        other = source

    edit_target = None
    if "editMessage" in carrier:
        edit = carrier["editMessage"]
        if not isinstance(edit, dict) or set(edit) != {"targetSentTimestamp", "dataMessage"}:
            return None
        if synced and carrier.keys() - {
            "editMessage",
            "destination",
            "destinationUuid",
            "destinationNumber",
        }:
            return None
        payload = edit.get("dataMessage")
        edit_target = edit.get("targetSentTimestamp")
        if type(edit_target) is not int or edit_target <= 0:
            return None
    else:
        payload = carrier if synced else carrier.get("dataMessage")
    if not isinstance(payload, dict):
        return None
    if (not synced or edit_target is not None) and payload.keys() & {
        "destination",
        "destinationUuid",
        "destinationNumber",
    }:
        return None
    if "groupInfo" in payload:
        if synced and any(
            carrier.get(key) is not None
            for key in (
                "destination",
                "destinationUuid",
                "destinationNumber",
            )
        ):
            return None
        group = payload["groupInfo"]
        if not isinstance(group, dict):
            return None
        identifier = group.get("groupId")
        if not isinstance(identifier, str) or not identifier or len(identifier) > 100:
            return None
        return Address(identifier, "group", source, from_me), payload, edit_target
    if other is None or (from_me and not synced):
        return None
    return Address(other, "direct", source, from_me), payload, edit_target
