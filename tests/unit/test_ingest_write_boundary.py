"""Check SQL parameter boundaries and the fail-closed writer behavior."""

from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import psycopg
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi.testclient import TestClient

from relance.db.fields import FieldProtector
from relance.ingest.app import create_app
from relance.ingest.envelope import Json
from relance.ingest.store import IngestStore

OWNER = UUID("00000000-0000-4000-8000-000000000001")
SENDER = "00000000-0000-4000-8000-000000000002"


def setup() -> tuple[IngestStore, MagicMock, FieldProtector]:
    protector = FieldProtector(AESGCM.generate_key(bit_length=256))
    store = IngestStore("postgresql:///synthetic_test", protector, OWNER)
    connect = MagicMock()
    store._connect = connect  # type: ignore[method-assign]
    return store, connect.return_value.__enter__.return_value, protector


def envelope(**fields: object) -> Json:
    return {
        "sourceUuid": SENDER,
        "sourceName": "Example contact",
        "dataMessage": {"timestamp": 100, "message": "Synthetic raw message", **fields},
    }


def test_unknown_source_sends_no_identifying_values_to_postgres() -> None:
    store, connection, _ = setup()
    connection.execute.return_value.fetchall.return_value = []
    assert store.ingest(envelope()) is None
    connection.execute.assert_called_once()
    args, _ = connection.execute.call_args
    assert args[1] == (False,) and "enabled" in args[0]


def test_second_allowlist_check_handles_concurrent_disable() -> None:
    store, connection, _ = setup()
    result = connection.execute.return_value
    known = uuid4()
    result.fetchall.return_value = [{"id": known, "external_id": SENDER, "type": "direct"}]
    result.fetchone.return_value = None
    assert store.ingest(envelope()) is None
    assert connection.execute.call_count == 2
    assert connection.execute.call_args.args[1] == (known, False)


def test_allowed_write_binds_protected_text_and_no_quote_body() -> None:
    store, connection, protector = setup()
    result = connection.execute.return_value
    known = uuid4()
    result.fetchall.side_effect = [
        [{"id": known, "external_id": SENDER, "type": "direct"}],
        [{"author_key": "me", "aci": None}],
    ]
    # Allowlist, no delete, the identity, the quote's own time, the insert.
    result.fetchone.side_effect = [{"id": known}, None, None, None, {"id": uuid4()}]
    frame = envelope(
        quote={"id": 99, "authorUuid": str(OWNER), "text": "Synthetic secret quote"},
        mentions=[{"uuid": str(OWNER)}],
        expiresInSeconds=30,
    )
    record = store.ingest(frame)
    assert record is not None
    calls = [call.args for call in connection.execute.call_args_list]
    assert "Synthetic raw message" not in repr(calls)
    assert "Synthetic secret quote" not in repr(calls)
    sql, args = next(call for call in calls if "INSERT INTO ingest.messages" in call[0])
    assert "ON CONFLICT" in sql
    assert (
        protector.reveal("message", record, args[8], key_version=args[9]) == "Synthetic raw message"
    )
    assert args[10:] == ("me", 99, False, True, 30)
    assert calls[-1][1] == ("message.created", known, record)


def test_ignores_non_text_and_invalid_envelopes() -> None:
    store, connection, _ = setup()
    known = uuid4()
    result = connection.execute.return_value
    result.fetchall.return_value = [{"id": known, "external_id": SENDER, "type": "direct"}]
    result.fetchone.return_value = {"id": known}
    for frame in (
        envelope(viewOnce=True),
        envelope(attachments=[{"id": "fixture"}]),
        envelope(timestamp=None),
        envelope(message=""),
        {"sourceUuid": "invalid", "dataMessage": {}},
        {"sourceUuid": str(OWNER), "dataMessage": {"message": "Example self"}},
        {
            "sourceUuid": str(OWNER),
            "syncMessage": {
                "sentMessage": {
                    "destinationUuid": str(OWNER),
                    "message": "Example self",
                }
            },
        },
    ):
        assert store.ingest(frame) is None
    for call in connection.execute.call_args_list:
        assert "INSERT" not in call.args[0]


def test_read_api_defaults_and_database_errors() -> None:
    store, connection, protector = setup()
    body_id = uuid4()
    token = "test-" * 10
    auth = {"Authorization": f"Bearer {token}"}
    with TestClient(create_app(store, token)) as client:
        response = client.get("/healthz")
        assert response.status_code == 200
        assert client.get("/v1/events").status_code == 401
        cursor = connection.execute.return_value
        cursor.fetchall.return_value = [
            {
                "seq": 2,
                "type": "message.created",
                "conversation_id": uuid4(),
                "message_id": body_id,
                "created_at": datetime.now(UTC),
            }
        ]
        assert client.get("/v1/events", params={"after": 1}, headers=auth).json()[0]["seq"] == 2
        assert connection.execute.call_args.args[1] == (1, 100)
        route = f"/v1/conversations/{uuid4()}/messages"
        cursor.fetchone.return_value = None
        assert client.get(route, headers=auth).status_code == 404
        cursor.fetchone.return_value = {"id": uuid4()}
        cursor.fetchall.return_value = [
            {
                "id": body_id,
                "body_enc": protector.protect("message", body_id, "Example"),
                "key_version": 1,
            }
        ]
        assert client.get(route, headers=auth).json() == [{"id": str(body_id), "text": "Example"}]
        connection.execute.side_effect = psycopg.Error("synthetic private diagnostic")
        assert client.get("/healthz").status_code == 503
        result = client.get("/v1/events", headers=auth)
        assert result.status_code == 503 and "synthetic" not in result.text


def test_owner_can_enable_and_disable_explicit_conversation() -> None:
    store, connection, _ = setup()
    known = uuid4()
    result = connection.execute.return_value
    result.fetchone.return_value = {"id": known}
    assert store.enable(SENDER, "direct", "Example contact") == known
    assert store.enable("synthetic-group", "group", "Example group", knowledge=True) == known
    assert store.disable(known)
    result.fetchone.return_value = None
    assert not store.disable(known)


def test_attachment_filename_uses_its_own_ciphertext_context() -> None:
    store, connection, protector = setup()
    result = connection.execute.return_value
    known = uuid4()
    result.fetchall.return_value = [{"id": known, "external_id": SENDER, "type": "direct"}]
    result.fetchone.side_effect = [{"id": known}, None, {"id": uuid4()}, {"id": uuid4()}]
    filename = "example-fixture.pdf"
    record = store.ingest(
        envelope(
            attachments=[
                {
                    "filename": filename,
                    "contentType": "application/pdf",
                    "size": 123,
                }
            ]
        )
    )
    assert record is not None
    calls = [call.args for call in connection.execute.call_args_list]
    assert filename not in repr(calls)
    _, args = next(call for call in calls if "INSERT INTO ingest.attachments" in call[0])
    assert args[1:5] == (record, "application/pdf", 123, False)
    assert protector.reveal("filename", args[0], args[5], key_version=args[6]) == filename


def test_edit_protects_replacement_and_appends_event() -> None:
    store, connection, protector = setup()
    result = connection.execute.return_value
    known, message = uuid4(), uuid4()
    result.fetchall.side_effect = [
        [{"id": known, "external_id": SENDER, "type": "direct"}],
        [
            {
                "id": message,
                "from_me": False,
                "aci": SENDER,
                "author_key": SENDER,
                "erased_at": None,
                "kind": "text",
            }
        ],
    ]
    # Allowlist, the named time twice, no delete, the stored edit.
    result.fetchone.side_effect = [
        {"id": known, "enabled": True},
        None,
        None,
        None,
        {"id": message},
    ]
    edited = {
        "sourceUuid": SENDER,
        "editMessage": {
            "targetSentTimestamp": 100,
            "dataMessage": {"timestamp": 120, "message": "Example edit"},
        },
    }
    assert store.ingest(edited) == message
    calls = [call.args for call in connection.execute.call_args_list]
    sql, args = next(call for call in calls if "SET body_enc =" in call[0])
    assert "edited_at <" in sql
    assert protector.reveal("message", message, args[0], key_version=args[1]) == "Example edit"
    assert calls[-1][1] == ("message.edited", known, message)
    assert "Example edit" not in repr(calls)


def test_delete_can_erase_after_disable_without_recording_a_missing_message() -> None:
    store, connection, _ = setup()
    result = connection.execute.return_value
    known, message = uuid4(), uuid4()
    for target in (message, None):
        connection.reset_mock()
        result.fetchall.side_effect = [
            [{"id": known, "external_id": SENDER, "type": "direct"}],
            [
                {
                    "id": target,
                    "from_me": False,
                    "aci": SENDER,
                    "author_key": SENDER,
                    "erased_at": None,
                    "kind": "text",
                }
            ]
            if target
            else [],
            [],
        ]
        result.fetchone.return_value = {"id": known, "enabled": False, "ts": 55}
        assert store.ingest(envelope(remoteDelete={"targetTimestamp": 55})) == target
        calls = [call.args for call in connection.execute.call_args_list]
        assert not any("INSERT INTO ingest.tombstones" in call[0] for call in calls)
        if target:
            assert any("SET body_enc = NULL" in call[0] for call in calls)
            assert calls[-1][1] == ("message.erased", known, message)
        else:
            assert not any("INSERT" in call[0] for call in calls)


def test_a_disabled_conversation_keeps_no_edit_time_of_an_unknown_message() -> None:
    store, connection, _ = setup()
    result = connection.execute.return_value
    known = uuid4()
    result.fetchall.side_effect = [[{"id": known, "external_id": SENDER, "type": "direct"}], []]
    result.fetchone.return_value = {"id": known, "enabled": False, "ts": 100}
    edited = {
        "sourceUuid": SENDER,
        "editMessage": {
            "targetSentTimestamp": 100,
            "dataMessage": {"timestamp": 120, "message": "Example edit"},
        },
    }
    assert store.ingest(edited) is None
    assert not any("INSERT" in call.args[0] for call in connection.execute.call_args_list)


def test_reaction_removal_is_timestamped_and_scoped_to_author() -> None:
    store, connection, _ = setup()
    result = connection.execute.return_value
    known, message, identity = uuid4(), uuid4(), uuid4()
    result.fetchall.side_effect = [
        [{"id": known, "external_id": SENDER, "type": "direct"}],
        [
            {
                "id": message,
                "from_me": True,
                "aci": None,
                "author_key": "me",
                "erased_at": None,
                "kind": "text",
            }
        ],
    ]
    result.fetchone.side_effect = [{"id": known}, None, {"id": identity}, {"message_id": message}]
    frame = envelope(
        reaction={
            "targetAuthorUuid": str(OWNER),
            "targetSentTimestamp": 55,
            "emoji": "✅",
            "isRemove": True,
        }
    )
    assert store.ingest(frame) == message
    calls = [call.args for call in connection.execute.call_args_list]
    sql, args = next(call for call in calls if "INSERT INTO ingest.reactions" in call[0])
    assert "reacted_at < EXCLUDED.reacted_at" in sql
    assert args[:3] == (message, str(identity), None) and args[-1] is True
    assert calls[-1][1] == ("message.reacted", known, message)


def test_snapshot_distinguishes_oversized_sources_and_keeps_the_quote_in_scope() -> None:
    store, connection, protector = setup()
    conversation, earlier, fresh = uuid4(), uuid4(), uuid4()
    captured = datetime(2026, 2, 3, tzinfo=UTC)

    def row(mid: UUID, stamp: int, text: str, **extra: object) -> dict[str, object]:
        return {
            "id": mid,
            "sent_ts_ms": stamp,
            "sent_at": captured,
            "quote_author_key": None,
            "quote_ts_ms": None,
            "body_enc": protector.protect("message", mid, text),
            "key_version": protector.key_version,
            **extra,
        }

    settings, scope, new, context, quote = (MagicMock() for _ in range(5))
    scope.fetchone.return_value = {
        "channel": "signal",
        "type": "direct",
        "knowledge_enabled": True,
        "captured_at": captured,
        "knowledge_generation": 2,
    }
    new.fetchall.return_value = [
        row(fresh, 2, "a" * 13_000, quote_author_key=SENDER, quote_ts_ms=1)
    ]
    context.fetchall.return_value = [row(earlier, 1, "Synthetic context")]
    quote.fetchall.return_value = [{"id": earlier}]
    peer, contact = MagicMock(), uuid4()
    peer.fetchone.return_value = {"id": contact}
    connection.execute.side_effect = [settings, scope, new, context, quote, peer]

    result = store.extraction_window(conversation, [fresh])

    assert result is not None
    assert result["peer"] == contact
    assert result["messages"][0]["text"] == "Synthetic context"
    assert result["messages"][1]["text"] is None
    assert result["oversized_ids"] == [fresh]
    assert result["knowledge_generation"] == 2
    assert result["quote_targets"] == {fresh: earlier}
    assert scope.fetchone.call_count == 1


def test_a_clock_change_in_the_session_zone_does_not_move_the_context_limit() -> None:
    store, connection, protector = setup()
    fresh = uuid4()
    captured = datetime(2026, 11, 2, 12, tzinfo=UTC)  # New York repeated an hour the day before.
    settings, scope, new, context, quote = (MagicMock() for _ in range(5))
    scope.fetchone.return_value = {
        "channel": "signal",
        "type": "direct",
        "knowledge_enabled": True,
        "captured_at": captured.astimezone(ZoneInfo("America/New_York")),
        "knowledge_generation": 2,
    }
    new.fetchall.return_value = [
        {
            "id": fresh,
            "sent_ts_ms": 2,
            "sent_at": captured,
            "quote_author_key": None,
            "quote_ts_ms": None,
            "body_enc": protector.protect("message", fresh, "Synthetic"),
            "key_version": protector.key_version,
        }
    ]
    context.fetchall.return_value = quote.fetchall.return_value = []
    connection.execute.side_effect = [settings, scope, new, context, quote]
    assert store.extraction_window(uuid4(), [fresh]) is not None
    oldest = connection.execute.call_args_list[3].args[1][-1]
    assert captured - oldest.astimezone(UTC) == timedelta(hours=72)
