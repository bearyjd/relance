"""Validate allowlist enforcement and read behavior on actual PostgreSQL."""

import asyncio
import os
import secrets
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import psycopg
import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi.testclient import TestClient
from psycopg.rows import DictRow

from relance.db.fields import FieldProtector
from relance.db.migrate import migrate
from relance.ingest.app import create_app
from relance.ingest.envelope import Json
from relance.ingest.store import IngestStore
from scripts.generate_corpus import SEED, generate

OWNER = UUID("00000000-0000-4000-8000-000000000001")
TOKEN = secrets.token_hex(24)


def test_allowlist_controls_storage_and_worker_api(tmp_path: Path) -> None:
    url = os.environ["DATABASE_URL"]
    migrate(url)
    field_key = AESGCM.generate_key(bit_length=256)
    store = IngestStore(url, FieldProtector(field_key), OWNER)
    assert store.ready() and asyncio.run(store.writer_ready())
    contacts = {f"p{index}": str(uuid4()) for index in range(1, 37)}
    allow = contacts["p1"]
    conversation = store.enable(allow, "direct", "Synthetic contact", knowledge=True)
    denied_body = "generated disabled message marker"
    denied_name = "generated disabled contact marker"
    quoted_body = "generated disabled quote marker"
    enabled_body = "generated enabled body marker"
    try:
        events_from_corpus = 0
        for index, segment in enumerate(generate(SEED)):
            for offset, message in enumerate(segment["messages"]):
                source = contacts[next(p for p in segment["participants"] if p != "me")]
                stamp = 1760000000000 + index * 8 + offset
                owner = message["from"] == "me"
                payload = {"timestamp": stamp, "message": message["text"]}
                if segment["conversation"]["type"] == "group":
                    payload["groupInfo"] = {
                        "groupId": segment["conversation_id"],
                        "type": "DELIVER",
                    }
                allowed = segment["conversation_id"] == "p1"
                if not allowed:
                    payload["message"] = denied_body + message["text"]
                envelope: Json = {
                    "sourceUuid": str(OWNER) if owner else source,
                    "sourceName": "Synthetic author" if allowed else denied_name,
                }
                if owner:
                    envelope["syncMessage"] = {
                        "sentMessage": {**payload, "destinationUuid": source}
                    }
                else:
                    envelope["dataMessage"] = payload
                result = store.ingest(envelope)
                assert (result is not None) == allowed
                events_from_corpus += allowed

        frame = {
            "sourceUuid": allow,
            "sourceName": "Synthetic contact",
            "dataMessage": {
                "timestamp": 1760000010000,
                "message": enabled_body,
                "expiresInSeconds": 30,
                "quote": {"authorUuid": contacts["p3"], "id": 1760000000001, "text": quoted_body},
            },
        }
        message_id = store.ingest(frame)
        assert message_id is not None
        assert store.ingest(frame) is None
        auth = {"Authorization": f"Bearer {TOKEN}"}
        with TestClient(create_app(store, TOKEN)) as client:
            assert client.get("/v1/events").status_code == 401
            response = client.get("/v1/events", params={"limit": 1000}, headers=auth)
            events = [
                event for event in response.json() if event["conversation_id"] == str(conversation)
            ]
            assert len(events) == events_from_corpus + 1
            assert {event["type"] for event in events} == {"message.created"}
            assert "marker" not in response.text
            route = f"/v1/conversations/{conversation}/messages"
            policy = f"/v1/conversations/{conversation}/policy"
            assert client.get(policy).status_code == 401
            assert client.get(policy, headers=auth).json() == {
                "channel": "signal",
                "type": "direct",
                "knowledge_enabled": True,
            }
            messages = client.get(route, headers=auth)
            row = messages.json()[-1]
            assert row["id"] == str(message_id) and row["text"] == enabled_body
            assert row["quote_author_key"] is None and row["quote_ts_ms"] is None
            assert contacts["p3"] not in messages.text
            assert row["expires_in_seconds"] == 30
            assert quoted_body not in messages.text
            window = f"/v1/conversations/{conversation}/window"
            oldest = events[0]["message_id"]
            response = client.get(window, params={"ids": oldest}, headers=auth)
            assert response.status_code == 200
            assert response.json()["messages"][-1]["id"] == oldest
            assert (
                client.get(window, params={"ids": [oldest, oldest]}, headers=auth).status_code
                == 422
            )
            assert client.get(window, params={"ids": oldest}).status_code == 401
            missing = client.get(window, params={"ids": [oldest, str(uuid4())]}, headers=auth)
            assert missing.status_code == 200 and missing.json() is None
            assert store.disable(conversation)
            assert client.get(policy, headers=auth).status_code == 404
            unavailable = client.get(window, params={"ids": oldest}, headers=auth)
            assert unavailable.status_code == 200 and unavailable.json() is None
            assert client.get(route, headers=auth).status_code == 404
            watermark = events[0]["seq"]
            assert client.get("/v1/events", headers=auth, params={"after": watermark}).json() == []
            assert store.enable(allow, "direct", "Synthetic contact") == conversation
            assert client.get("/v1/events", headers=auth, params={"after": watermark}).json()
            assert store.disable(conversation)
            frame["dataMessage"]["timestamp"] = 1760000010001  # type: ignore[index]
            assert store.ingest(frame) is None

        with psycopg.connect(url) as connection:
            rows = connection.execute(
                "SELECT count(*) FROM ingest.identities WHERE value = ANY(%s)",
                (list(contacts.values()),),
            ).fetchone()
            assert rows == (1,)
            exported: list[bytes] = []
            for statement in (
                "COPY ingest.contacts TO STDOUT",
                "COPY ingest.identities TO STDOUT",
                "COPY ingest.messages TO STDOUT",
                "COPY ingest.events TO STDOUT",
            ):
                with connection.cursor().copy(statement) as dump:
                    exported.extend(bytes(chunk) for chunk in dump)
        artifact = tmp_path / "database-copy.txt"
        artifact.write_bytes(b"".join(exported))
        for text in (denied_name, denied_body, quoted_body, enabled_body):
            assert text.encode() not in artifact.read_bytes()
    finally:
        with psycopg.connect(url) as connection:
            connection.execute(
                "DELETE FROM ingest.events WHERE conversation_id = %s", (conversation,)
            )
            connection.execute("DELETE FROM ingest.conversations WHERE id = %s", (conversation,))
            connection.execute(
                "DELETE FROM ingest.contacts WHERE id IN "
                "(SELECT contact_id FROM ingest.identities WHERE value = %s)",
                (allow,),
            )


def test_window_uses_one_snapshot_during_a_concurrent_erasure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    url = os.environ["DATABASE_URL"]
    migrate(url)
    store = IngestStore(url, FieldProtector(secrets.token_bytes(32)), OWNER)
    sender, outsider = str(uuid4()), str(uuid4())
    conversation = store.enable(sender, "direct", "Synthetic source")
    elsewhere = store.enable(outsider, "direct", "Synthetic elsewhere")
    now = int(datetime.now(UTC).timestamp() * 1000)
    prior = store.ingest(
        {
            "sourceUuid": sender,
            "dataMessage": {"timestamp": now - 3000, "message": "Synthetic context"},
        }
    )
    fresh = store.ingest(
        {
            "sourceUuid": sender,
            "dataMessage": {"timestamp": now - 2000, "message": "Synthetic task"},
        }
    )
    foreign = store.ingest(
        {
            "sourceUuid": outsider,
            "dataMessage": {"timestamp": now - 1000, "message": "Synthetic other"},
        }
    )
    assert prior is not None and fresh is not None and foreign is not None
    try:
        assert store.extraction_window(conversation, [fresh, foreign]) is None
        decode = store._decoded_messages

        def erase_between_reads(rows: list[DictRow]) -> list[dict[str, Any]]:
            monkeypatch.undo()
            store.ingest(
                {
                    "sourceUuid": sender,
                    "dataMessage": {
                        "timestamp": now,
                        "remoteDelete": {"timestamp": now, "targetTimestamp": now - 3000},
                    },
                }
            )
            return decode(rows)

        monkeypatch.setattr(store, "_decoded_messages", erase_between_reads)
        before = store.extraction_window(conversation, [fresh])
        assert before is not None
        assert [record["id"] for record in before["messages"]] == [prior, fresh]
        after = store.extraction_window(conversation, [fresh])
        assert after is not None
        assert [record["id"] for record in after["messages"]] == [fresh]
        assert store.extraction_window(conversation, [prior]) is None
    finally:
        with psycopg.connect(url) as connection:
            connection.execute(
                "DELETE FROM ingest.events WHERE conversation_id = ANY(%s)",
                ([conversation, elsewhere],),
            )
            connection.execute(
                "DELETE FROM ingest.conversations WHERE id = ANY(%s)", ([conversation, elsewhere],)
            )


def test_window_omits_quote_when_an_out_of_window_record_makes_it_ambiguous() -> None:
    url = os.environ["DATABASE_URL"]
    migrate(url)
    store = IngestStore(url, FieldProtector(secrets.token_bytes(32)), OWNER)
    sender = str(uuid4())
    conversation = store.enable(sender, "direct", "Synthetic quotes")
    now = int(datetime.now(UTC).timestamp() * 1000)
    target = store.ingest(
        {
            "sourceUuid": sender,
            "dataMessage": {"timestamp": now - 2000, "message": "Synthetic context"},
        }
    )
    reply = store.ingest(
        {
            "sourceUuid": sender,
            "dataMessage": {
                "timestamp": now - 1000,
                "message": "Synthetic reply",
                "quote": {"id": now - 2000, "authorUuid": sender},
            },
        }
    )
    assert target is not None and reply is not None
    try:
        snapshot = store.extraction_window(conversation, [reply])
        assert snapshot is not None
        assert snapshot["quote_targets"] == {reply: target}
        with psycopg.connect(url) as connection:
            connection.execute(
                """
                INSERT INTO ingest.messages
                  (conversation_id, channel, from_me, author_identity_id, author_key,
                   sent_ts_ms, sent_at, kind, dedupe_ordinal, erased_at, erased_reason,
                   writer_revision)
                SELECT conversation_id, channel, from_me, author_identity_id, author_key,
                       sent_ts_ms, sent_at, kind, 1, now(), 'remote', writer_revision
                  FROM ingest.messages WHERE id = %s
                """,
                (target,),
            )
        ambiguous = store.extraction_window(conversation, [reply])
        assert ambiguous is not None
        assert [record["id"] for record in ambiguous["messages"]] == [target, reply]
        assert ambiguous["quote_targets"] == {}
    finally:
        with psycopg.connect(url) as connection:
            connection.execute(
                "DELETE FROM ingest.events WHERE conversation_id = %s", (conversation,)
            )
            connection.execute("DELETE FROM ingest.conversations WHERE id = %s", (conversation,))
