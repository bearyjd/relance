"""The data message exactly as signal-cli 0.14.11 writes it: JsonDataMessage states its flags."""

import pytest

from relance.ingest.message_types import Content, edit_body, message_content

PLAIN = {
    "timestamp": 1_760_000_000_000,
    "message": "hi",
    "expiresInSeconds": 0,
    "isExpirationUpdate": False,
    "viewOnce": False,
    "isEndSession": False,
    "isProfileKeyUpdate": False,
    "hasProfileKey": True,
}


def test_a_plain_message_and_its_edit_are_kept() -> None:
    assert message_content(PLAIN) == Content("text", "hi")
    assert edit_body({**PLAIN, "message": "changed"}) == "changed"


@pytest.mark.parametrize(
    "flag", ["isExpirationUpdate", "isEndSession", "isProfileKeyUpdate", "viewOnce"]
)
def test_a_control_or_view_once_message_is_not_stored(flag: str) -> None:
    assert message_content({**PLAIN, flag: True}) is None


def test_a_reply_to_a_story_is_kept() -> None:
    reply = {**PLAIN, "storyContext": {"authorUuid": "x", "sentTimestamp": 1}}
    assert message_content(reply) == Content("text", "hi")


def test_a_long_message_is_text_and_can_be_edited() -> None:
    long = {**PLAIN, "attachments": [{"contentType": "text/x-signal-plain", "size": 3000}]}
    assert message_content(long) == Content("text", "hi")
    assert edit_body({**long, "message": "changed"}) == "changed"
