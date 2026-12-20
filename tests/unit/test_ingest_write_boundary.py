"""Check SQL parameter boundaries and the fail-closed writer behavior."""

from datetime import UTC, datetime
from unittest.mock import MagicMock
from uuid import UUID, uuid4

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
    result.fetchone.side_effect = [{"id": known}, None, None, {"id": uuid4()}]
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
    assert args[10:] == ("me", 99, True, 30)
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
