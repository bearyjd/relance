from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from relance.db.fields import FieldProtector
from relance.ingest.identity import ContactBook, ContactConflict, resolve_identity


def book_with_cursor() -> tuple[ContactBook, MagicMock]:
    book = ContactBook("postgresql:///synthetic_test")
    connect = MagicMock()
    book._connect = connect  # type: ignore[method-assign]
    return book, connect.return_value.__enter__.return_value


def test_numbers_are_observations_on_an_aci_not_a_lookup_key() -> None:
    protector = FieldProtector(AESGCM.generate_key(bit_length=256))
    connection = MagicMock()
    identity = uuid4()
    contact_aci = str(uuid4())
    connection.execute.return_value.fetchone.return_value = {"id": identity}
    assert (
        resolve_identity(
            connection,
            contact_aci,
            "Example",
            number="+12025550101",
            protector=protector,
            observed_at_ms=100,
        )
        == identity
    )
    calls = [call.args for call in connection.execute.call_args_list]
    assert calls[0][1] == calls[1][1] == (contact_aci,)
    assert "ON CONFLICT (identity_id)" in calls[2][0]
    identity_arg, encrypted, version, observed = calls[2][1]
    assert identity_arg == identity and observed == 100
    assert (
        protector.reveal("signal_number", identity, encrypted, key_version=version)
        == "+12025550101"
    )
    assert "+12025550101" not in repr(calls)


def test_merge_moves_existing_ids_and_records_them_for_undo() -> None:
    book, connection = book_with_cursor()
    source, target, identity = uuid4(), uuid4(), uuid4()
    cursor = connection.execute.return_value
    with pytest.raises(ContactConflict, match="distinct"):
        book.merge(source, source)
    cursor.fetchall.side_effect = [[{"id": source}, {"id": target}], [{"id": identity}]]
    cursor.fetchone.return_value = {"id": 15}
    assert book.merge(source, target) == 15
    recorded, audited = connection.execute.call_args_list[-2:]
    assert recorded.args[1] == (source, target, [identity])
    action, subject, detail = audited.args[1]
    assert (action, subject, detail.obj) == ("contact.merged", target, {"merge": 15})

    cursor.fetchall.side_effect = [[{"id": source}, {"id": target}], [{"id": identity}]]
    cursor.fetchone.side_effect = [
        {
            "source_contact_id": source,
            "target_contact_id": target,
            "moved_identity_ids": [identity],
        },
        None,
    ]
    book.undo(15)
    recorded, audited = connection.execute.call_args_list[-2:]
    assert recorded.args[1] == (15,)
    action, subject, detail = audited.args[1]
    assert (action, subject, detail.obj) == ("contact.merge_undone", target, {"merge": 15})


def test_undo_refuses_incomplete_reversal() -> None:
    book, connection = book_with_cursor()
    source, target, identity = uuid4(), uuid4(), uuid4()
    cursor = connection.execute.return_value
    cursor.fetchall.side_effect = [[{"id": source}, {"id": target}], []]
    cursor.fetchone.side_effect = [
        {
            "source_contact_id": source,
            "target_contact_id": target,
            "moved_identity_ids": [identity],
        },
        None,
    ]
    with pytest.raises(ContactConflict, match="since moved"):
        book.undo(15)
