import secrets
from unittest.mock import create_autospec
from uuid import uuid4

import psycopg
import pytest
from fastapi.testclient import TestClient

from relance.db.fields import InvalidProtectedField
from relance.ingest.app import create_app
from relance.ingest.store import IngestStore


def test_ingest_routes_use_generic_failures_and_deny_unsigned_reads(
    caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    database = create_autospec(IngestStore, instance=True)
    token = secrets.token_hex(24)
    scope = uuid4()
    auth = {"Authorization": f"Bearer {token}"}
    database.ready.return_value = False
    database.messages.return_value = None
    database.conversation_policy.return_value = None
    with TestClient(create_app(database, token)) as browser:
        assert browser.get("/healthz").status_code == 503
        database.ready.return_value = True
        assert browser.get("/healthz").json() == {"status": "ok"}

        for path, method, args, detail in [
            ("/v1/events", database.events, (0, 100), "Ingest database unavailable"),
            (
                f"/v1/conversations/{scope}/messages",
                database.messages,
                (scope, 100),
                "Messages unavailable",
            ),
            (
                f"/v1/conversations/{scope}/policy",
                database.conversation_policy,
                (scope,),
                "Conversation policy unavailable",
            ),
        ]:
            before = database.mock_calls.copy()
            assert browser.get(path).status_code == 401
            assert (
                browser.get(path, headers={"Authorization": "Bearer wrong-fixture"}).status_code
                == 401
            )
            assert database.mock_calls == before
            method.assert_not_called()
            method.side_effect = psycopg.OperationalError("synthetic private database failure")
            failed = browser.get(path, headers=auth)
            assert failed.status_code == 503
            assert failed.json() == {"detail": detail}
            method.assert_called_once_with(*args)
            method.side_effect = None

        assert browser.get(f"/v1/conversations/{scope}/messages", headers=auth).status_code == 404
        assert browser.get(f"/v1/conversations/{scope}/policy", headers=auth).status_code == 404
        database.conversation_policy.return_value = {
            "channel": "signal",
            "type": "group",
            "knowledge_enabled": False,
        }
        response = browser.get(f"/v1/conversations/{scope}/policy", headers=auth)
        assert response.json() == database.conversation_policy.return_value
        database.messages.side_effect = InvalidProtectedField("synthetic corrupt body marker")
        response = browser.get(f"/v1/conversations/{scope}/messages", headers=auth)
        assert response.status_code == 503
        assert response.json() == {"detail": "Messages unavailable"}

    captured = capsys.readouterr()
    emitted = caplog.text + captured.out + captured.err
    assert "synthetic private database failure" not in emitted
    assert "synthetic corrupt body marker" not in emitted
