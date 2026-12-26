import pytest

from relance.ingest.message_types import (
    Content,
    Reaction,
    edit_body,
    message_action,
    message_content,
)


@pytest.mark.parametrize(
    ("payload", "kind", "text"),
    [
        ({"message": "Example", "previews": [{"title": "Omitted"}]}, "text", "Example"),
        ({"contacts": [{"name": {"givenName": "Omitted"}}]}, "contact_card", "[contact card]"),
        ({"sticker": {"stickerId": 1}}, "sticker", "[sticker]"),
        (
            {"pollCreate": {"question": "Which plan?", "options": ["One", "Two"]}},
            "poll",
            "Which plan?\nOne\nTwo",
        ),
    ],
)
def test_message_content_selects_only_supported_text(
    payload: dict[str, object],
    kind: str,
    text: str,
) -> None:
    parsed = message_content(payload)
    assert parsed is not None and parsed.kind == kind and parsed.body == text
    assert not parsed.attachments


def test_attachment_selected_metadata_without_fetching_media() -> None:
    payload = {
        "attachments": [
            {
                "id": "synthetic-object",
                "filename": "../../example.pdf",
                "size": 128,
                "caption": "Example caption",
                "contentType": "application/pdf; name=synthetic-private.pdf",
            }
        ]
    }
    parsed = message_content(payload)
    assert isinstance(parsed, Content)
    assert parsed.body == "Example caption"
    assert parsed.attachments[0].filename == "../../example.pdf"
    assert parsed.attachments[0].size == 128
    assert parsed.attachments[0].content_type == "application/pdf"
    payload["attachments"][0]["isVoiceNote"] = True
    voice = message_content(payload)
    assert voice is not None and voice.kind == "voice_note" and voice.body == "[voice note]"


@pytest.mark.parametrize(
    "extra",
    [
        {"viewOnce": True},
        {"groupInfo": {"type": "UPDATE"}},
        {"reaction": {"emoji": "✅"}},
        {"remoteDelete": {"targetTimestamp": 1}},
        {"adminDelete": {"targetTimestamp": 1}},
        {"isExpirationUpdate": True},
        {"payment": {"note": "Omitted"}},
        {"attachments": [{"contentType": "not\nmetadata"}]},
        {"pollCreate": {"question": "Which plan?", "options": [1]}},
        {"sticker": {"stickerId": 1}, "contacts": [{"name": "Example"}]},
    ],
)
def test_control_or_malformed_payload_is_not_normalized_as_text(extra: dict[str, object]) -> None:
    assert message_content({"message": "Synthetic text", **extra}) is None


@pytest.mark.parametrize("value", ["text", "✅✅", "", None, {}])
def test_reaction_add_accepts_only_one_supported_emoji(value: object) -> None:
    fields = {"targetSentTimestamp": 1, "targetAuthorUuid": "fixture", "emoji": value}
    assert (
        message_action({"reaction": {**fields, "isRemove": False}}, author="fixture", group=False)
        is None
    )
    assert message_action(
        {"reaction": {**fields, "isRemove": True}}, author="fixture", group=False
    ) == (Reaction(1, "fixture", None, True))


def test_reaction_zwj_emoji_and_safe_edit_body() -> None:
    payload = {
        "reaction": {
            "targetSentTimestamp": 1,
            "targetAuthorUuid": "fixture",
            "emoji": "👩‍💻",
            "isRemove": False,
        }
    }
    assert message_action(payload, author="fixture", group=False) == Reaction(
        1, "fixture", "👩‍💻", False
    )
    assert edit_body({"message": ""}) == ""
    assert (
        edit_body({"message": "Replacement", "attachments": [{"contentType": "image/png"}]}) is None
    )
    result = message_content({"attachments": [{"contentType": "application/x-private-fixture"}]})
    assert result is not None and result.attachments[0].content_type == "application/octet-stream"
