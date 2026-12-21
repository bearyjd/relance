"""Owner contact pages and preferences for identities seen in enabled chats."""

from collections.abc import Callable
from dataclasses import dataclass, field
from uuid import UUID

import psycopg
from psycopg.rows import DictRow, dict_row

Connection = psycopg.Connection[DictRow]


class ContactUnavailable(LookupError):
    """The contact has no visible enabled conversation."""


@dataclass(frozen=True)
class ContactPage:
    contact: DictRow = field(repr=False)
    conversations: list[DictRow] = field(repr=False)
    notes: list[DictRow] = field(repr=False)
    items: list[DictRow] = field(default_factory=list, repr=False)


class Contacts:
    def __init__(self, url: str) -> None:
        self._url = url

    def _connect(self) -> Connection:
        connection = psycopg.connect(
            self._url, row_factory=dict_row, connect_timeout=3, options="-c statement_timeout=5000"
        )
        connection.isolation_level = psycopg.IsolationLevel.READ_COMMITTED
        return connection

    def list_rows(self) -> list[DictRow]:
        with self._connect() as connection:
            return connection.execute(
                """
                SELECT contact.id, contact.display_name, COALESCE(pref.vip, false) AS vip
                  FROM ingest.contacts contact
                  LEFT JOIN crm.contact_prefs pref ON pref.contact_id = contact.id
                 WHERE EXISTS (
                    SELECT 1 FROM ingest.identities identity
                    JOIN ingest.messages source ON source.author_identity_id = identity.id
                    JOIN ingest.conversations conversation
                      ON conversation.id = source.conversation_id
                     WHERE identity.contact_id = contact.id AND conversation.enabled
                 )
                 ORDER BY contact.display_name, contact.id LIMIT 101
                """
            ).fetchall()

    def render[T](self, contact: UUID, draw: Callable[[ContactPage], T]) -> T:
        with self._connect() as connection:
            scope = connection.execute(
                """
                SELECT conversation.id, conversation.title
                  FROM ingest.conversations conversation
                 WHERE conversation.enabled AND EXISTS (
                    SELECT 1 FROM ingest.identities identity
                    JOIN ingest.messages source ON source.author_identity_id = identity.id
                     WHERE identity.contact_id = %s AND source.conversation_id = conversation.id
                 )
                 ORDER BY conversation.id LIMIT 50 FOR SHARE OF conversation
                """,
                (contact,),
            ).fetchall()
            if not scope:
                raise ContactUnavailable
            person = connection.execute(
                "SELECT contact.display_name, COALESCE(pref.vip, false) AS vip "
                "FROM ingest.contacts contact "
                "LEFT JOIN crm.contact_prefs pref ON pref.contact_id = contact.id "
                "WHERE contact.id = %s",
                (contact,),
            ).fetchone()
            if person is None:
                raise ContactUnavailable
            notes = connection.execute(
                """
                SELECT subject, body FROM knowledge.notes
                 WHERE contact_id = %s AND origin IN ('web', 'command') AND NOT source_redacted
                   AND (conversation_id IS NULL OR conversation_id = ANY(%s))
                 ORDER BY created_at DESC, id LIMIT 50
                """,
                (contact, [row["id"] for row in scope]),
            ).fetchall()
            items = connection.execute(
                """
                SELECT item.ref, item.kind, item.summary, item.status, conversation.title,
                       conversation.id AS conversation_id
                  FROM crm.items item
                  JOIN ingest.identities identity ON identity.id = item.identity_id
                  JOIN ingest.conversations conversation ON conversation.id = item.conversation_id
                 WHERE identity.contact_id = %s AND conversation.id = ANY(%s)
                   AND conversation.enabled AND NOT item.source_redacted
                   AND NOT EXISTS (
                       SELECT 1 FROM crm.item_source_privacy link
                       LEFT JOIN ingest.messages source ON source.id = link.message_id
                        AND source.conversation_id = conversation.id
                       WHERE link.item_id = item.id
                        AND (source.id IS NULL OR source.erased_reason = 'remote')
                   )
                 ORDER BY item.updated_at DESC, item.ref LIMIT 50
                """,
                (contact, [row["id"] for row in scope]),
            ).fetchall()
            return draw(
                ContactPage(person, sorted(scope, key=lambda row: row["title"]), notes, items)
            )

    @staticmethod
    def _require_visible(connection: Connection, contact: UUID) -> None:
        enabled = connection.execute(
            """
            SELECT conversation.id FROM ingest.conversations conversation
             WHERE conversation.enabled AND EXISTS (
                SELECT 1 FROM ingest.identities identity
                JOIN ingest.messages source ON source.author_identity_id = identity.id
                 WHERE identity.contact_id = %s AND source.conversation_id = conversation.id
             )
             ORDER BY conversation.id LIMIT 1 FOR SHARE OF conversation
            """,
            (contact,),
        ).fetchone()
        if enabled is None:
            raise ContactUnavailable

    def set_vip(self, connection: Connection, contact: UUID, vip: bool) -> None:
        self._require_visible(connection, contact)
        connection.execute(
            "INSERT INTO crm.contact_prefs (contact_id, vip) VALUES (%s, %s) "
            "ON CONFLICT (contact_id) DO UPDATE SET vip = EXCLUDED.vip",
            (contact, vip),
        )

    def note(self, connection: Connection, contact: UUID, subject: str, body: str) -> None:
        subject, body = subject.strip(), body.strip()
        if not 1 <= len(subject) <= 200 or not 1 <= len(body) <= 4000 or "\x00" in subject + body:
            raise ValueError("Invalid contact note")
        self._require_visible(connection, contact)
        note = connection.execute(
            "INSERT INTO knowledge.notes (contact_id, origin, subject, body) "
            "VALUES (%s, 'web', %s, %s) RETURNING id",
            (contact, subject, body),
        ).fetchone()
        if note is None:
            raise RuntimeError("Could not save the note")
        connection.execute(
            "INSERT INTO knowledge.sink_deliveries (note_id, sink, op) "
            "VALUES (%s, 'vault', 'upsert')",
            (note["id"],),
        )
