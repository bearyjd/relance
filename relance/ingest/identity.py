"""Resolve Signal identities by ACI and support explicit, reversible contact merges."""

import re
from contextlib import nullcontext
from uuid import UUID, uuid4

import psycopg
from psycopg.rows import DictRow, dict_row

from relance.db import audit
from relance.db.fields import FieldProtector

E164 = re.compile(r"\+[1-9][0-9]{7,14}\Z")


def resolve_identity(
    connection: psycopg.Connection[DictRow],
    author: str,
    name: object,
    *,
    protector: FieldProtector,
    number: object = None,
    observed_at_ms: int | None = None,
) -> UUID:
    connection.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 41))", (author,))
    row = connection.execute(
        "UPDATE ingest.identities SET last_seen = now() "
        "WHERE channel = 'signal' AND kind = 'aci' AND value = %s RETURNING id",
        (author,),
    ).fetchone()
    if row is None:
        contact_id = uuid4()
        label = (
            name.encode("utf-8", "replace").decode("utf-8")[:200].replace("\x00", "")
            if (isinstance(name, str))
            else ""
        )
        connection.execute(
            "INSERT INTO ingest.contacts (id, display_name) VALUES (%s, %s)",
            (contact_id, label or "Signal contact"),
        )
        identity = uuid4()
        connection.execute(
            "INSERT INTO ingest.identities (id, contact_id, channel, kind, value) "
            "VALUES (%s, %s, 'signal', 'aci', %s)",
            (identity, contact_id, author),
        )
    else:
        identity = UUID(str(row["id"]))
    if isinstance(number, str) and E164.fullmatch(number) and observed_at_ms is not None:
        connection.execute(
            "INSERT INTO ingest.signal_numbers "
            "(identity_id, number_enc, key_version, observed_at_ms) "
            "VALUES (%s, %s, %s, %s) ON CONFLICT (identity_id) DO UPDATE "
            "SET number_enc = EXCLUDED.number_enc, key_version = EXCLUDED.key_version, "
            "observed_at_ms = EXCLUDED.observed_at_ms "
            "WHERE ingest.signal_numbers.observed_at_ms < EXCLUDED.observed_at_ms",
            (
                identity,
                protector.protect("signal_number", identity, number),
                protector.key_version,
                observed_at_ms,
            ),
        )
    return identity


class ContactConflict(ValueError):
    """The requested contact move cannot be applied to current identities."""


def lock_contacts(
    connection: psycopg.Connection[DictRow],
    source: UUID,
    target: UUID,
) -> None:
    contacts = connection.execute(
        "SELECT id FROM ingest.contacts WHERE id = ANY(%s) ORDER BY id FOR UPDATE",
        ([source, target],),
    ).fetchall()
    if len(contacts) != 2:
        raise ContactConflict("Both distinct contacts must exist")


class ContactBook:
    def __init__(self, database_url: str) -> None:
        self._database_url = database_url

    def _connect(self) -> psycopg.Connection[DictRow]:
        return psycopg.connect(
            self._database_url,
            row_factory=dict_row,
            connect_timeout=3,
            options="-c statement_timeout=5000",
        )

    def merge(
        self,
        source: UUID,
        target: UUID,
        *,
        transaction: psycopg.Connection[DictRow] | None = None,
    ) -> int:
        if source == target:
            raise ContactConflict("Select two distinct contacts")
        with nullcontext(transaction) if transaction is not None else self._connect() as connection:
            lock_contacts(connection, source, target)
            moved = connection.execute(
                "UPDATE ingest.identities SET contact_id = %s WHERE contact_id = %s RETURNING id",
                (target, source),
            ).fetchall()
            if not moved:
                raise ContactConflict("The source contact has no identities")
            entry = connection.execute(
                "INSERT INTO ingest.merge_log (source_contact_id, target_contact_id, "
                "moved_identity_ids) "
                "VALUES (%s, %s, %s) RETURNING id",
                (source, target, [row["id"] for row in moved]),
            ).fetchone()
            if entry is None:
                raise ContactConflict("The contact merge could not be recorded")
            merge_id = int(entry["id"])
            audit.append(connection, "contact.merged", target, merge=merge_id)
            return merge_id

    def undo(
        self, merge_id: int, *, transaction: psycopg.Connection[DictRow] | None = None
    ) -> None:
        with nullcontext(transaction) if transaction is not None else self._connect() as connection:
            entry = connection.execute(
                "SELECT source_contact_id, target_contact_id, moved_identity_ids "
                "FROM ingest.merge_log WHERE id = %s AND undone_at IS NULL FOR UPDATE",
                (merge_id,),
            ).fetchone()
            if entry is None:
                raise ContactConflict("The requested merge is unavailable")
            source, target = entry["source_contact_id"], entry["target_contact_id"]
            identities = entry["moved_identity_ids"]
            lock_contacts(connection, source, target)
            later = connection.execute(
                "SELECT 1 FROM ingest.merge_log WHERE id > %s AND undone_at IS NULL "
                "AND moved_identity_ids && %s LIMIT 1",
                (merge_id, identities),
            ).fetchone()
            if later is not None:
                raise ContactConflict("Undo the later move of those identities first")
            moved = connection.execute(
                "UPDATE ingest.identities SET contact_id = %s "
                "WHERE id = ANY(%s) AND contact_id = %s RETURNING id",
                (source, identities, target),
            ).fetchall()
            if len(moved) != len(identities):
                raise ContactConflict("One or more merged identities have since moved")
            connection.execute(
                "UPDATE ingest.merge_log SET undone_at = now() WHERE id = %s",
                (merge_id,),
            )
            audit.append(connection, "contact.merge_undone", target, merge=merge_id)
