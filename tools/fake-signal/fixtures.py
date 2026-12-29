"""Fictional signal-cli receive payloads, in deterministic replay order."""

from typing import Any

Json = dict[str, Any]

SELF = "00000000-0000-4000-8000-000000000001"
CONTACT = "00000000-0000-4000-8000-000000000002"
GROUP = "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAE="
START = 1760000000000


def data(timestamp: int, **fields: Any) -> Json:
    """A data message with the fields signal-cli 0.14.11 states on every one."""
    return {
        "timestamp": timestamp,
        "message": None,
        "expiresInSeconds": 0,
        "isExpirationUpdate": False,
        "viewOnce": False,
        "isEndSession": False,
        "isProfileKeyUpdate": False,
        "hasProfileKey": True,
        **fields,
    }


def sent(destination: str, **fields: Any) -> Json:
    return {
        "destination": destination,
        "destinationUuid": destination,
        "destinationNumber": None,
        **fields,
    }


def replay() -> list[Json]:
    group = {"groupId": GROUP, "groupName": "Example planning", "type": "DELIVER", "revision": 1}
    quote = {"id": START, "authorUuid": CONTACT, "text": "Synthetic quoted text"}
    attachment = {
        "id": "example-file",
        "contentType": "application/pdf",
        "filename": "example.pdf",
        "size": 128,
        "caption": "Example caption",
        "isVoiceNote": False,
    }
    edit = {"targetSentTimestamp": START, "dataMessage": data(START + 8, message="Edited")}
    events: list[tuple[str, Json]] = [
        (CONTACT, {"dataMessage": data(START, message="Could you check the example?")}),
        (
            SELF,
            {
                "syncMessage": {
                    "sentMessage": sent(CONTACT, **data(START + 1, message="I will check it"))
                }
            },
        ),
        (
            SELF,
            {
                "syncMessage": {
                    "sentMessage": sent(SELF, **data(START + 2, message="note Example reminder"))
                }
            },
        ),
        (CONTACT, {"dataMessage": data(START + 3, message="Example answer", quote=quote)}),
        (
            CONTACT,
            {
                "dataMessage": data(
                    START + 4,
                    contacts=[{"name": {"givenName": "Example"}}],
                    previews=[{"url": "https://example.test/", "title": "Example"}],
                )
            },
        ),
        (CONTACT, {"dataMessage": data(START + 5, attachments=[attachment])}),
        (
            CONTACT,
            {
                "dataMessage": data(
                    START + 6,
                    attachments=[
                        {
                            **attachment,
                            "contentType": "audio/aac",
                            "filename": "example.aac",
                            "isVoiceNote": True,
                            "caption": None,
                        }
                    ],
                )
            },
        ),
        (
            CONTACT,
            {
                "dataMessage": data(
                    START + 7,
                    reaction={
                        "emoji": "✅",
                        "targetAuthorUuid": CONTACT,
                        "targetSentTimestamp": START,
                        "isRemove": False,
                    },
                )
            },
        ),
        (CONTACT, {"editMessage": edit}),
        (CONTACT, {"dataMessage": data(START + 9, remoteDelete={"targetTimestamp": START})}),
        (
            CONTACT,
            {
                "dataMessage": data(
                    START + 10,
                    message="Example group message",
                    groupInfo=group,
                    mentions=[{"uuid": SELF, "start": 0, "length": 7}],
                )
            },
        ),
        (
            CONTACT,
            {"dataMessage": data(START + 11, message="Example with timer", expiresInSeconds=60)},
        ),
        (CONTACT, {"dataMessage": data(START + 12, viewOnce=True, attachments=[attachment])}),
        (
            CONTACT,
            {
                "dataMessage": data(
                    START + 13,
                    groupInfo=group,
                    adminDelete={"targetAuthorUuid": CONTACT, "targetTimestamp": START + 10},
                )
            },
        ),
        (CONTACT, {"dataMessage": data(START + 14, groupInfo={**group, "type": "UPDATE"})}),
        (
            CONTACT,
            {"callMessage": {"hangupMessage": {"id": START, "type": "NORMAL", "deviceId": 1}}},
        ),
        (CONTACT, {"dataMessage": data(START + 16, sticker={"packId": "00", "stickerId": 1})}),
        (
            CONTACT,
            {
                "dataMessage": data(
                    START + 17,
                    pollCreate={
                        "question": "Which example?",
                        "allowMultiple": False,
                        "options": ["One", "Two"],
                    },
                )
            },
        ),
        (CONTACT, {"typingMessage": {"action": "STARTED", "timestamp": START + 18}}),
        (
            CONTACT,
            {
                "receiptMessage": {
                    "when": START + 19,
                    "isDelivery": True,
                    "isRead": False,
                    "isViewed": False,
                    "timestamps": [START + 1],
                }
            },
        ),
        (CONTACT, {"dataMessage": data(START + 20, payment={"note": "Example payment"})}),
        (CONTACT, {"storyMessage": {"allowsReplies": False}}),
        (
            SELF,
            {
                "syncMessage": {
                    "sentMessage": sent(
                        CONTACT,
                        editMessage={
                            "targetSentTimestamp": START + 1,
                            "dataMessage": data(START + 22, message="Example revised response"),
                        },
                    )
                }
            },
        ),
        (CONTACT, {"dataMessage": data(START + 23, expiresInSeconds=120, isExpirationUpdate=True)}),
        (
            CONTACT,
            {
                "dataMessage": data(
                    START + 24,
                    reaction={
                        "emoji": "✅",
                        "targetAuthorUuid": CONTACT,
                        "targetSentTimestamp": START,
                        "isRemove": True,
                    },
                )
            },
        ),
    ]
    return [
        {
            "account": SELF,
            "envelope": {
                "source": author,
                "sourceNumber": None,
                "sourceUuid": author,
                "sourceName": "Example owner" if author == SELF else "Example contact",
                "sourceDevice": 2 if author == SELF else 1,
                "timestamp": START + index,
                "serverReceivedTimestamp": START + index,
                "serverDeliveredTimestamp": START + index,
                "isUnidentifiedSender": False,
                **payload,
            },
        }
        for index, (author, payload) in enumerate(events)
    ]
