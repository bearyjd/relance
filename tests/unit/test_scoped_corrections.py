import secrets
from unittest.mock import MagicMock
from uuid import uuid4

import psycopg
import pytest

from relance.crm.corrections import CorrectionStore
from relance.db.fields import FieldProtector, InvalidProtectedField
from relance.ingest.versions import SourceRevision


def cursor(*, row: object = None, rows: list[dict[str, object]] | None = None) -> MagicMock:
    result = MagicMock()
    result.fetchone.return_value = row
    result.fetchall.return_value = [] if rows is None else rows
    return result


def test_owner_feedback_binds_ciphertexts_to_row_and_field() -> None:
    protector = FieldProtector(secrets.token_bytes(32))
    store = CorrectionStore("synthetic", protector)
    connection = MagicMock()
    connection.autocommit = False
    isolation = cursor(row={"transaction_isolation": "read committed"})
    contact, scope, item, message = uuid4(), uuid4(), uuid4(), uuid4()
    source = {
        "message_id": message,
        "excerpt": protector.protect("message", message, "Synthetic task evidence"),
        "available": True,
        "edited_at": None,
        "quote_author_key": None,
        "quote_ts_ms": None,
        "key_version": protector.key_version,
    }
    connection.execute.side_effect = [
        isolation,
        cursor(row=(1,)),
        cursor(row={"id": item, "identity_id": contact, "kind": "ask"}),
        cursor(rows=[source]),
        cursor(row={"count": 1}),
        cursor(),
        cursor(),
    ]
    assert store.record(connection, scope, 1, "wrong", "Synthetic correction")
    written = connection.execute.call_args_list[-2].args[1]
    assert written[1:6] == ("wrong", item, scope, contact, [message])
    assert connection.execute.call_args.args[1] == (written[0], [message], [None], [None], [None])
    assert (
        protector.reveal("correction_input", written[0], written[6], key_version=written[9])
        == "Synthetic task evidence"
    )
    with pytest.raises(InvalidProtectedField):
        protector.reveal("correction_wrong", written[0], written[6], key_version=written[9])

    connection.reset_mock()
    connection.execute.side_effect = [isolation, cursor()]
    assert not store.record(connection, scope, 1, "done", "Completed")
    assert connection.execute.call_count == 2


def test_correction_loader_returns_generic_errors_for_unreadable_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    protector = FieldProtector(secrets.token_bytes(32))
    store = CorrectionStore("synthetic", protector)
    manager = MagicMock()
    connection = manager.__enter__.return_value
    monkeypatch.setattr(psycopg, "connect", lambda *args, **kwargs: manager)
    row_id, scope = uuid4(), uuid4()
    row: dict[str, object] = {
        "id": row_id,
        "action": "not_a_task",
        "key_version": protector.key_version,
        "input_enc": protector.protect("correction_input", row_id, "Private synthetic evidence"),
        "wrong_enc": protector.protect("correction_wrong", row_id, "Synthetic task"),
        "right_enc": protector.protect("correction_right", row_id, "Not synthetic work"),
    }
    revision, gone = SourceRevision(uuid4(), None, None, None), uuid4()

    def linked() -> MagicMock:
        kept = {"correction_id": row_id, "expired": False, **vars(revision)}
        return cursor(rows=[kept, {**kept, "expired": True, "id": gone}])

    connection.execute.side_effect = [cursor(rows=[row]), linked()]
    [found] = store.load(scope)
    assert found.conversation_id == scope and found.sources == (
        revision,
        SourceRevision(gone, None, None, None),
    )
    assert found.expired == {gone}
    assert found.example.action == "not_a_task"
    assert found.example.excerpt == "Private synthetic evidence"
    assert connection.execute.call_args_list[0].args[1][0] == scope

    unreadable = cursor(rows=[{**row, "wrong_enc": row["input_enc"]}])
    connection.execute.side_effect = [unreadable, linked()]
    with pytest.raises(InvalidProtectedField, match="Correction examples could not be read"):
        store.load(scope)


def test_feedback_does_not_write_for_unverified_classifications() -> None:
    protector = FieldProtector(secrets.token_bytes(32))
    store = CorrectionStore("synthetic", protector)
    connection = MagicMock()
    scope, item, message = uuid4(), uuid4(), uuid4()
    opening = [
        cursor(row={"transaction_isolation": "read committed"}),
        cursor(row=(1,)),
        cursor(row={"id": item, "identity_id": None, "kind": "ask"}),
    ]
    with pytest.raises(ValueError, match="owner action transaction"):
        store.record(connection, scope, 1, "done", "Synthetic completion")
    connection.autocommit = False
    connection.execute.side_effect = [cursor(row={"transaction_isolation": "repeatable read"})]
    with pytest.raises(ValueError, match="read committed"):
        store.record(connection, scope, 1, "done", "Synthetic completion")
    connection.execute.side_effect = [*opening[:2], cursor()]
    assert not store.record(connection, scope, 1, "done", "Synthetic completion")

    source = {
        "message_id": message,
        "available": True,
        "excerpt": None,
        "edited_at": None,
        "quote_author_key": None,
        "quote_ts_ms": None,
        "key_version": protector.key_version,
    }
    for candidate, count in ((source, 0), ({**source, "available": False}, 1), (source, 1)):
        connection.reset_mock()
        connection.execute.side_effect = [
            *opening,
            cursor(rows=[candidate]),
            cursor(row={"count": count}),
        ]
        assert not store.record(connection, scope, 1, "done", "Synthetic completion")
        assert connection.execute.call_count == 5
