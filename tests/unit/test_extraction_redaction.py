import json
import secrets
from typing import cast

import pytest

from relance.extraction.provider import ExtractionInput
from relance.extraction.redaction import redact


def request_with_text(text: str) -> ExtractionInput:
    return {
        "now": "2026-02-03T09:00:00Z",
        "timezone": "UTC",
        "conversation": {"type": "direct", "knowledge": True},
        "participants": ["me", "p1"],
        "open_items": [{"ref": 1, "kind": "ask", "who": "p1", "summary": text}],
        "examples": [],
        "context": [{"mid": "m1", "from": "me", "ts": "2026-02-03T08:00:00Z", "text": text}],
        "new": [
            {"mid": "m2", "from": "p1", "ts": "2026-02-03T08:05:00Z", "text": text, "quote": "m1"}
        ],
    }


@pytest.mark.parametrize(
    "identifier",
    [
        "synthetic" + "@" + "example.test",
        "https://example.test/path?contact=synthetic%40example.test",
        "www.example.test/path",
        "example.test/path?reference=synthetic",
        "+1 " + "202" + " 555 0100",
        "202–555–0100",
        "202\u202f555\u202f0100",
        "GB00 TEST 0000 0000 0000 00",
        "GB00\u202fTEST\u202f0000\u202f0000\u202f0000\u202f00",
        "0000 1111 2222 3333",
    ],
)
def test_redaction_covers_provider_text_and_restores_only_current_request(identifier: str) -> None:
    text = f"Bring {identifier} by 2026-02-03."
    original = request_with_text(text)
    result, redactions = redact(original)
    serialized = json.dumps(result)
    assert identifier not in serialized
    assert "2026-02-03" in serialized
    assert result["context"][0]["text"] == result["new"][0]["text"]
    assert result["open_items"][0]["summary"] == result["new"][0]["text"]
    assert result["new"][0]["quote"] == "m1"
    assert original["new"][0]["text"] == text
    outgoing = result["new"][0]["text"]
    assert redactions.restore_text("summary", outgoing) == text
    with pytest.raises(ValueError, match="display fields"):
        redactions.restore_text("sources", outgoing)
    other_result, other_redactions = redact(original)
    assert other_result["new"][0]["text"] != outgoing
    assert other_redactions.restore_text("summary", outgoing) == outgoing


def test_plain_text_and_untyped_examples() -> None:
    original = request_with_text("An ordinary message")
    result, redactions = redact(original)
    assert result["new"][0]["text"] == "An ordinary message"
    assert redactions.restore_text("summary", "An ordinary message") == "An ordinary message"
    original["examples"].append({"untyped": 12_345_678})
    with pytest.raises(ValueError, match="require a redaction schema"):
        redact(original)


def test_wire_request_copies_only_reviewed_fields() -> None:
    original = request_with_text("An ordinary message")
    cast(dict[str, object], original)["extra"] = "private metadata"
    cast(dict[str, object], original["new"][0])["extra"] = "private metadata"
    cast(dict[str, object], original["open_items"][0])["extra"] = "private metadata"
    cast(dict[str, object], original["conversation"])["extra"] = "private metadata"
    result, _ = redact(original)
    assert "private metadata" not in json.dumps(result)
    assert result["new"][0]["mid"] == "m2"
    assert result["new"][0]["from"] == "p1"
    assert result["new"][0]["quote"] == "m1"


def test_unaliased_identifiers_and_invalid_metadata_fail_closed() -> None:
    original = request_with_text("An ordinary message")
    original["new"][0]["from"] = "real contact name"
    with pytest.raises(ValueError, match="request-local aliases"):
        redact(original)
    original["new"][0]["from"] = "p1"
    original["new"][0]["ts"] = "not a timestamp"
    with pytest.raises(ValueError, match="Invalid extraction timestamp"):
        redact(original)
    original["timezone"] = "Unknown/Zone"
    with pytest.raises(ValueError, match="Invalid extraction timezone"):
        redact(original)


def test_adjacent_date_stays_visible(monkeypatch: pytest.MonkeyPatch) -> None:
    nonce = "555" + "a" * 29
    monkeypatch.setattr(secrets, "token_hex", lambda _size: nonce)
    number = "202–555–0100"
    text = f"Callback {number} 2026-02-03"
    result, redactions = redact(request_with_text(text))
    outgoing = result["new"][0]["text"]
    placeholder = f"[[relance-{nonce}-0]]"
    assert outgoing == f"Callback {placeholder} 2026-02-03"
    assert redactions.restore_text("summary", placeholder) == number
    assert redactions.restore_text("summary", outgoing) == text


def test_typed_corrections_are_redacted_without_restorable_example_values() -> None:
    live = "live@example.test"
    original = request_with_text(live)
    private = "fixture@example.test"
    example_link = "https://example.test/reference"
    example_value = "third@example.test"
    original["examples"] = [
        {
            "action": "wrong",
            "excerpt": f"Ask {private}",
            "previous": f"Save {example_link}",
            "corrected": f"It was a reminder for {example_value}",
        }
    ]
    safe, redactions = redact(original)
    assert safe["examples"] == [
        {
            "action": "wrong",
            "excerpt": "Ask [redacted example value]",
            "previous": "Save [redacted example value]",
            "corrected": "It was a reminder for [redacted example value]",
        }
    ]
    assert (
        redactions.restore_text("summary", "[redacted example value]") == "[redacted example value]"
    )
    assert redactions.restore_text("text", safe["new"][0]["text"]) == live
    assert {private, example_link, example_value}.isdisjoint(redactions._values.values())
