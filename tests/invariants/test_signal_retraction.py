"""Invariant 5: deletion payloads are handled as retractions, never stored as text."""

from relance.ingest.message_types import Deletion, message_action, message_content

AUTHOR = "00000000-0000-4000-8000-000000000001"
OTHER = "00000000-0000-4000-8000-000000000002"


def test_remote_delete_targets_its_author_without_persisting_text() -> None:
    payload = {
        "remoteDelete": {"targetTimestamp": 15, "targetAuthorUuid": OTHER},
        "message": "Synthetic body must never be stored",
    }
    assert message_content(payload) is None
    assert message_action(payload, author=AUTHOR, group=False) == Deletion(15, AUTHOR)


def test_admin_delete_must_be_a_group_event() -> None:
    payload = {"adminDelete": {"targetTimestamp": 15, "targetAuthorUuid": OTHER}}
    assert message_content(payload) is None
    assert message_action(payload, author=AUTHOR, group=False) is None
    assert message_action(payload, author=AUTHOR, group=True) == Deletion(15, OTHER)


def test_ambiguous_retractions_are_dropped() -> None:
    payload = {
        "remoteDelete": {"targetTimestamp": 15},
        "adminDelete": {"targetTimestamp": 20, "targetAuthorUuid": OTHER},
    }
    assert message_action(payload, author=AUTHOR, group=True) is None
    assert message_content(payload) is None
