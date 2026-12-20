"""Validate ACI-first identity, number updates, merge lineage, and undo."""

import os
from concurrent.futures import ThreadPoolExecutor
from uuid import UUID, uuid4

import psycopg
import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from relance.db.fields import FieldProtector
from relance.db.migrate import migrate
from relance.ingest.identity import ContactBook, ContactConflict
from relance.ingest.store import IngestStore

FIRST_NUMBER = "+12025550101"
SECOND_NUMBER = "+12025550102"
START = 1_760_000_000_000


def test_acl_aci_observations_and_reversible_merge() -> None:
    url = os.environ["DATABASE_URL"]
    migrate(url)
    owner = UUID("00000000-0000-4000-8000-000000000001")
    protector = FieldProtector(AESGCM.generate_key(bit_length=256))
    store = IngestStore(url, protector, owner)
    book = ContactBook(url)
    first, second, third = (str(uuid4()) for _ in range(3))
    acis = [first, second, third]
    conversations = [store.enable(who, "direct", "Synthetic contact") for who in acis]
    history: list[int] = []

    def receive(who: str, number: str, offset: int) -> UUID | None:
        return store.ingest(
            {
                "sourceUuid": who,
                "sourceNumber": number,
                "sourceName": "Synthetic author",
                "dataMessage": {"timestamp": START + offset, "message": "Example"},
            }
        )

    def identity_rows() -> dict[str, tuple[UUID, UUID, str]]:
        with psycopg.connect(url) as connection:
            return {
                aci: (
                    identity,
                    contact,
                    protector.reveal(
                        "signal_number",
                        identity,
                        blob,
                        key_version=version,
                    ),
                )
                for aci, identity, contact, blob, version in connection.execute(
                    "SELECT i.value, i.id, i.contact_id, n.number_enc, n.key_version "
                    "FROM ingest.identities i "
                    "JOIN ingest.signal_numbers n ON n.identity_id = i.id WHERE i.value = ANY(%s)",
                    (acis,),
                ).fetchall()
            }

    try:
        assert receive(first, FIRST_NUMBER, 1)
        original_identity, first_contact, _ = identity_rows()[first]
        assert receive(first, SECOND_NUMBER, 3)
        assert receive(first, FIRST_NUMBER, 2)  # An older delivery cannot restore the old number.
        assert receive(second, SECOND_NUMBER, 4)
        assert receive(third, FIRST_NUMBER, 5)
        original = identity_rows()
        assert original[first] == (original_identity, first_contact, SECOND_NUMBER)
        assert original[second][2] == SECOND_NUMBER
        first_contact, second_contact, third_contact = [original[who][1] for who in acis]
        assert len({first_contact, second_contact, third_contact}) == 3
        denied = str(uuid4())
        assert receive(denied, FIRST_NUMBER, 6) is None
        with psycopg.connect(url) as connection:
            assert (
                connection.execute(
                    "SELECT 1 FROM ingest.identities WHERE value = %s",
                    (denied,),
                ).fetchone()
                is None
            )

        def stored_observation() -> tuple[object, ...] | None:
            with psycopg.connect(url) as connection:
                return connection.execute(
                    "SELECT number_enc, key_version, observed_at_ms FROM ingest.signal_numbers "
                    "WHERE identity_id = %s",
                    (original_identity,),
                ).fetchone()

        protected = stored_observation()
        assert protected is not None
        assert (
            store.ingest(
                {
                    "sourceUuid": first,
                    "sourceNumber": FIRST_NUMBER,
                    "dataMessage": {
                        "timestamp": START + 20,
                        "message": "Synthetic disabled group",
                        "groupInfo": {"groupId": "unconfigured-synthetic-group", "type": "DELIVER"},
                    },
                }
            )
            is None
        )
        assert stored_observation() == protected

        history.append(book.merge(first_contact, second_contact))
        merged = identity_rows()
        assert merged[first] == (original_identity, second_contact, SECOND_NUMBER)
        assert merged[second] == original[second]
        history.append(book.merge(second_contact, third_contact))
        with pytest.raises(ContactConflict, match="later move"):
            book.undo(history[0])
        book.undo(history[1])
        assert identity_rows() == merged

        def undo_once(merge_id: int) -> bool:
            try:
                book.undo(merge_id)
            except ContactConflict:
                return False
            return True

        with ThreadPoolExecutor(max_workers=2) as pool:
            assert sorted(pool.map(undo_once, [history[0], history[0]])) == [False, True]
        assert identity_rows() == original

        def move(pair: tuple[UUID, UUID]) -> int:
            return book.merge(*pair)

        with ThreadPoolExecutor(max_workers=2) as pool:
            concurrent = list(
                pool.map(
                    move,
                    [
                        (first_contact, second_contact),
                        (second_contact, third_contact),
                    ],
                )
            )
        history.extend(concurrent)
        final = identity_rows()
        assert final[second][1] == final[third][1] == third_contact
        assert final[first][1] in {second_contact, third_contact}
        for merge in sorted(concurrent, reverse=True):
            book.undo(merge)
        assert identity_rows() == original
    finally:
        with psycopg.connect(url) as connection:
            retired = connection.execute(
                "SELECT source_contact_id FROM ingest.merge_log WHERE id = ANY(%s)",
                (history,),
            ).fetchall()
            connection.execute("DELETE FROM ingest.merge_log WHERE id = ANY(%s)", (history,))
            connection.execute(
                "DELETE FROM ingest.events WHERE conversation_id = ANY(%s)",
                (conversations,),
            )
            connection.execute(
                "DELETE FROM ingest.conversations WHERE id = ANY(%s)",
                (conversations,),
            )
            contacts = connection.execute(
                "SELECT DISTINCT contact_id FROM ingest.identities WHERE value = ANY(%s)",
                (acis,),
            ).fetchall()
            connection.execute(
                "DELETE FROM ingest.contacts WHERE id = ANY(%s)",
                ([row[0] for row in contacts + retired],),
            )
