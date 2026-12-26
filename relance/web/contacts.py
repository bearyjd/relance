"""Owner contact pages and preferences for identities seen in enabled chats."""

from collections.abc import Callable
from dataclasses import dataclass, field
from uuid import UUID

import psycopg
from psycopg.rows import DictRow

from relance.db import audit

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
    def render_index[T](self, connection: Connection, draw: Callable[[list[DictRow]], T]) -> T:
        candidates = connection.execute(
            """
            SELECT contact.id FROM ingest.contacts contact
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
        ids = [row["id"] for row in candidates]
        connection.execute("SELECT ingest.web_lock_contacts(%s)", (ids,))
        rows = connection.execute(
            """
            SELECT contact.id, contact.display_name, COALESCE(pref.vip, false) AS vip
              FROM ingest.contacts contact
              LEFT JOIN crm.contact_prefs pref ON pref.contact_id = contact.id
              JOIN LATERAL (
                SELECT conversation.id FROM ingest.conversations conversation
                 WHERE conversation.enabled AND EXISTS (
                    SELECT 1 FROM ingest.identities identity
                    JOIN ingest.messages source ON source.author_identity_id = identity.id
                     WHERE identity.contact_id = contact.id
                       AND source.conversation_id = conversation.id
                 )
                 ORDER BY conversation.id LIMIT 1 FOR SHARE OF conversation
              ) witness ON true
             WHERE contact.id = ANY(%s)
             ORDER BY contact.display_name, contact.id
            """,
            (ids,),
        ).fetchall()
        return draw(rows)

    def render[T](
        self, connection: Connection, contact: UUID, draw: Callable[[ContactPage], T]
    ) -> T:
        connection.execute("SELECT ingest.web_lock_contacts(%s)", ([contact],))
        scope = connection.execute(
            """
            SELECT conversation.id, conversation.title, conversation.channel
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
            "SELECT contact.id, contact.display_name, COALESCE(pref.vip, false) AS vip "
            "FROM ingest.contacts contact "
            "LEFT JOIN crm.contact_prefs pref ON pref.contact_id = contact.id "
            "WHERE contact.id = %s",
            (contact,),
        ).fetchone()
        if person is None:
            raise ContactUnavailable
        notes = connection.execute(
            """
            SELECT subject, body, conversation_id FROM knowledge.notes
             WHERE contact_id = %s AND origin IN ('web', 'command') AND NOT source_redacted
               AND (conversation_id IS NULL OR conversation_id = ANY(%s))
             ORDER BY created_at DESC, id LIMIT 50
            """,
            (contact, [row["id"] for row in scope]),
        ).fetchall()
        items = connection.execute(
            """
            SELECT item.ref, item.kind, item.channel, item.summary, item.status, conversation.title,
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
        channels = {row["id"]: row["channel"] for row in scope}
        for note in notes:
            note["channel"] = channels.get(note.pop("conversation_id", None))
        return draw(ContactPage(person, sorted(scope, key=lambda row: row["title"]), notes, items))

    def contact_for_item(self, connection: Connection, ref: int) -> UUID:
        if not 1 <= ref <= 2**63 - 1:
            raise ContactUnavailable
        current = connection.execute(
            "SELECT identity.contact_id FROM crm.items item "
            "JOIN ingest.identities identity ON identity.id = item.identity_id "
            "WHERE item.ref = %s",
            (ref,),
        ).fetchone()
        if current is None:
            raise ContactUnavailable
        contact = UUID(str(current["contact_id"]))
        connection.execute("SELECT ingest.web_lock_contacts(%s)", ([contact],))
        visible = connection.execute(
            """
            SELECT 1 FROM crm.items item
              JOIN ingest.identities identity ON identity.id = item.identity_id
              JOIN ingest.conversations conversation ON conversation.id = item.conversation_id
             WHERE item.ref = %s AND identity.contact_id = %s AND conversation.enabled
               AND NOT item.source_redacted AND NOT EXISTS (
                   SELECT 1 FROM crm.item_source_privacy link
                   LEFT JOIN ingest.messages source ON source.id = link.message_id
                    AND source.conversation_id = conversation.id
                   WHERE link.item_id = item.id
                     AND (source.id IS NULL OR source.erased_reason = 'remote')
               )
             FOR SHARE OF conversation
            """,
            (ref, contact),
        ).fetchone()
        if visible is None:
            raise ContactUnavailable
        return contact

    def set_vip(self, connection: Connection, contact: UUID, vip: bool) -> None:
        updated = connection.execute(
            "SELECT crm.web_set_vip(%s, %s) AS updated", (contact, vip)
        ).fetchone()
        if updated is None or not updated["updated"]:
            raise ContactUnavailable
        audit.append(connection, "contact.vip_set", contact, vip=vip)

    def note(
        self, connection: Connection, contact: UUID, scope: UUID, subject: str, body: str
    ) -> None:
        subject, body = subject.strip(), body.strip()
        if not 1 <= len(subject) <= 200 or not 1 <= len(body) <= 4000 or "\x00" in subject + body:
            raise ValueError("Invalid contact note")
        recorded = connection.execute(
            "SELECT knowledge.web_add_contact_note(%s, %s, %s, %s) AS recorded",
            (contact, scope, subject, body),
        ).fetchone()
        if recorded is None or not recorded["recorded"]:
            raise ContactUnavailable
