"""Transactional default-deny storage for enabled conversations."""

import asyncio
import re
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from time import time_ns
from typing import Any
from uuid import UUID, uuid4

import psycopg
from psycopg import sql
from psycopg.rows import DictRow, dict_row

from relance.db import audit
from relance.db.fields import FieldProtector, InvalidProtectedField
from relance.db.limits import LIMITS

from .envelope import Address, ConversationType, Json, aci, message_address
from .identity import E164, resolve_identity
from .message_types import Deletion, Reaction, edit_body, message_action, message_content

EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
MAX_TS = 253402300799999
MAX_WINDOW_BODY_CHARS = 12_000
ROOM_ID = re.compile(r"![A-Za-z0-9._~=+/-]{1,200}(:[A-Za-z0-9.:\[\]-]{1,200})?")
MESSAGE_COLUMNS = sql.SQL(
    "id, from_me, author_key, sent_at, sent_ts_ms, kind, body_enc, key_version, "
    "quote_author_key, quote_ts_ms, mentions_me, expires_in_seconds, edited_at"
)


@dataclass(frozen=True)
class Target:
    id: UUID
    author_key: str
    erased: bool
    deleted: bool  # erased because it was deleted for everyone, not because it expired
    kind: str
    sent: int  # the message's own time, whichever of its times named it


# The times that name one message: its own, and those of the edits that lead back to it.
ORIGINAL = """
WITH RECURSIVE back(ts) AS (
    SELECT %(sent)s::bigint
    UNION ALL
    SELECT link.target_ts_ms FROM ingest.edit_timestamps link JOIN back ON link.edit_ts_ms = back.ts
     WHERE link.conversation_id = %(conversation)s AND link.author_aci = %(author)s
)
SELECT min(ts) AS ts FROM back
"""
DELETED = """
WITH RECURSIVE family(ts) AS (
    SELECT %(sent)s::bigint
    UNION
    SELECT link.edit_ts_ms FROM ingest.edit_timestamps link
      JOIN family ON link.target_ts_ms = family.ts
     WHERE link.conversation_id = %(conversation)s AND link.author_aci = %(author)s
)
SELECT EXISTS (
    SELECT 1 FROM ingest.tombstones gone JOIN family ON gone.sent_ts_ms = family.ts
     WHERE gone.conversation_id = %(conversation)s AND gone.author_aci = %(author)s
) AS deleted
"""


class AmbiguousTarget(ValueError):
    """Signal did not supply enough metadata to identify one message."""


def timestamp(value: object) -> int | None:
    return value if type(value) is int and 0 < value <= MAX_TS else None


def mutation_timestamp(envelope: Json, payload: Json, target: int) -> int | None:
    sent = timestamp(payload.get("timestamp"))
    received = timestamp(envelope.get("serverReceivedTimestamp"))
    now = time_ns() // 1_000_000
    reference = min(now, received) if received is not None else now
    # Permit clock skew without letting future mutations pin the latest state.
    return sent if sent is not None and target <= sent <= reference + 5 * 60 * 1000 else None


def append_event(
    connection: psycopg.Connection[DictRow],
    kind: str,
    conversation: UUID,
    message: UUID | None = None,
) -> None:
    # Serialize sequence assignment through commit so an after-sequence reader cannot skip a row.
    connection.execute("SELECT pg_advisory_xact_lock(72, 2)")
    connection.execute(
        "INSERT INTO ingest.events (type, conversation_id, message_id) VALUES (%s, %s, %s)",
        (kind, conversation, message),
    )


def deleted_for_everyone(message: DictRow) -> bool:
    """Whether a delete was already applied. Expiry leaves derived text for a delete to redact."""
    return message["erased_at"] is not None and message["erased_reason"] != "retention"


# The title of a chat switched on before anyone named it, as auto_enable_chat writes it.
NEW_CHAT = "New chat"


class IngestStore:
    def __init__(self, database_url: str, protector: FieldProtector, owner: UUID) -> None:
        self._database_url = database_url
        self._protector = protector
        self._owner = str(owner)

    def number(self, identity: UUID, sealed: bytes, *, key_version: int) -> str | None:
        """Open a stored phone number, or return None if it cannot be read as one."""
        try:
            number = self._protector.reveal(
                "signal_number", identity, bytes(sealed), key_version=key_version
            )
        except InvalidProtectedField:
            return None
        return number if E164.fullmatch(number) else None

    def _connect(self) -> psycopg.Connection[DictRow]:
        return psycopg.connect(self._database_url, row_factory=dict_row, **LIMITS)

    def ready(self) -> bool:
        try:
            with self._connect() as connection:
                connection.execute("SELECT 1 FROM ingest.conversations LIMIT 0")
        except psycopg.Error:
            return False
        return True

    def last_event_age(self) -> float | None:
        """Seconds since ingest last recorded a change, or None before the first one."""
        with self._connect() as connection:
            row = connection.execute(
                "SELECT GREATEST(0, extract(epoch FROM clock_timestamp() - created_at))::float8 "
                "AS age FROM ingest.events ORDER BY seq DESC LIMIT 1"
            ).fetchone()
        return None if row is None else float(row["age"])

    async def writer_ready(self) -> bool:
        try:
            async with asyncio.timeout(4):
                connection = await psycopg.AsyncConnection.connect(
                    self._database_url,
                    connect_timeout=3,
                    options="-c statement_timeout=3000",
                )
                async with connection:
                    cursor = await connection.execute(
                        "SELECT NOT current_setting('transaction_read_only')::boolean AND "
                        "has_schema_privilege('ingest', 'USAGE') AND "
                        "EXISTS (SELECT 1 FROM pg_attribute "
                        "WHERE attrelid = to_regclass('ingest.messages') "
                        "AND attname = 'writer_revision' AND attnotnull "
                        "AND NOT atthasdef AND NOT attisdropped) AND "
                        "EXISTS (SELECT 1 FROM pg_attribute "
                        "WHERE attrelid = to_regclass('ingest.messages') "
                        "AND attname = 'quote_lost' AND NOT attisdropped) AND "
                        "EXISTS (SELECT 1 FROM pg_attribute "
                        "WHERE attrelid = to_regclass('ingest.tombstones') "
                        "AND attname = 'author_aci' AND NOT attisdropped) AND "
                        "EXISTS (SELECT 1 FROM pg_attribute "
                        "WHERE attrelid = to_regclass('ingest.reactions') "
                        "AND attname = 'removed' AND NOT attisdropped) AND "
                        "bool_and(COALESCE(has_table_privilege(to_regclass(relation), privilege), "
                        "false)) FROM (VALUES "
                        "('ingest.conversations', 'SELECT'), ('ingest.conversations', 'UPDATE'), "
                        "('ingest.contacts', 'INSERT'), ('ingest.identities', 'SELECT'), "
                        "('ingest.identities', 'UPDATE'), ('ingest.identities', 'INSERT'), "
                        "('ingest.messages', 'SELECT'), ('ingest.messages', 'INSERT'), "
                        "('ingest.events', 'INSERT'), ('ingest.attachments', 'INSERT'), "
                        "('ingest.attachments', 'DELETE'), ('ingest.attachments', 'SELECT'), "
                        "('ingest.messages', 'UPDATE'), "
                        "('ingest.reactions', 'INSERT'), ('ingest.reactions', 'UPDATE'), "
                        "('ingest.reactions', 'DELETE'), ('ingest.reactions', 'SELECT'), "
                        "('ingest.tombstones', 'SELECT'), ('ingest.tombstones', 'INSERT'), "
                        "('ingest.edit_timestamps', 'SELECT'), "
                        "('ingest.edit_timestamps', 'INSERT'), "
                        "('ingest.signal_numbers', 'SELECT'), ('ingest.signal_numbers', 'INSERT'), "
                        "('ingest.signal_numbers', 'UPDATE')) "
                        "AS required(relation, privilege)"
                    )
                    row = await cursor.fetchone()
                    return row == (True,)
        except (TimeoutError, psycopg.Error):
            return False

    def enable(
        self,
        external_id: str,
        kind: ConversationType,
        title: str,
        *,
        knowledge: bool = False,
        transaction: psycopg.Connection[DictRow] | None = None,
    ) -> UUID:
        external_id = external_id.strip()
        if kind == "direct":
            valid = aci(external_id) is not None and external_id != self._owner
        elif kind == "group":
            valid = bool(external_id) and len(external_id) <= 100 and "\x00" not in external_id
        else:
            valid = False
        if not valid:
            raise ValueError("Invalid conversation identifier")
        with nullcontext(transaction) if transaction is not None else self._connect() as connection:
            row = connection.execute(
                "INSERT INTO ingest.conversations (channel, external_id, type, title, enabled, "
                "knowledge_enabled, enabled_at) VALUES ('signal', %s, %s, %s, true, %s, now()) "
                "ON CONFLICT (channel, external_id) DO UPDATE SET enabled = true, "
                "knowledge_enabled = EXCLUDED.knowledge_enabled, title = EXCLUDED.title, "
                "enabled_at = CASE WHEN ingest.conversations.enabled THEN "
                "ingest.conversations.enabled_at ELSE now() END, disabled_at = NULL "
                "WHERE ingest.conversations.type = EXCLUDED.type RETURNING id",
                (external_id, kind, title[:200].replace("\x00", ""), knowledge),
            ).fetchone()
            if row is None:
                raise ValueError("Conversation type conflicts with existing setting")
            identifier = UUID(str(row["id"]))
            audit.append(connection, "conversation.enabled", identifier, knowledge=knowledge)
            return identifier

    def create_whatsapp(
        self,
        kind: ConversationType,
        title: str,
        *,
        knowledge: bool,
        transaction: psycopg.Connection[DictRow],
    ) -> UUID:
        """Create and enable a conversation for exports, which name no chat identifier."""
        title = title.replace("\x00", "").strip()
        if kind not in ("direct", "group") or not 1 <= len(title) <= 200:
            raise ValueError("Invalid conversation")
        identifier = uuid4()
        transaction.execute(
            "INSERT INTO ingest.conversations (id, channel, external_id, type, title, enabled, "
            "knowledge_enabled, enabled_at) VALUES (%s, 'whatsapp', %s, %s, %s, true, %s, now())",
            (identifier, str(identifier), kind, title, knowledge),
        )
        audit.append(transaction, "conversation.enabled", identifier, knowledge=knowledge)
        return identifier

    def enable_whatsapp(
        self,
        conversation: UUID,
        *,
        knowledge: bool,
        transaction: psycopg.Connection[DictRow],
    ) -> bool:
        row = transaction.execute(
            "UPDATE ingest.conversations SET enabled = true, knowledge_enabled = %s, "
            "enabled_at = now(), disabled_at = NULL "
            "WHERE channel = 'whatsapp' AND id = %s AND NOT enabled AND NOT purging "
            "RETURNING id",
            (knowledge, conversation),
        ).fetchone()
        if row is None:
            return False
        audit.append(transaction, "conversation.enabled", conversation, knowledge=knowledge)
        return True

    def enable_bridged(
        self,
        room: str,
        kind: ConversationType,
        title: str,
        *,
        knowledge: bool,
        transaction: psycopg.Connection[DictRow],
    ) -> UUID:
        """Allow one Matrix room of the WhatsApp bridge, named by its room ID."""
        room, title = room.strip(), title.replace("\x00", "").strip()
        if not ROOM_ID.fullmatch(room) or kind not in ("direct", "group"):
            raise ValueError("Invalid room")
        if not 1 <= len(title) <= 200:
            raise ValueError("Invalid conversation")
        row = transaction.execute(
            "INSERT INTO ingest.conversations (channel, external_id, type, title, enabled, "
            "knowledge_enabled, enabled_at) VALUES ('whatsapp', %s, %s, %s, true, %s, now()) "
            "ON CONFLICT (channel, external_id) DO UPDATE SET enabled = true, "
            "knowledge_enabled = EXCLUDED.knowledge_enabled, title = EXCLUDED.title, "
            "enabled_at = CASE WHEN ingest.conversations.enabled THEN "
            "ingest.conversations.enabled_at ELSE now() END, disabled_at = NULL "
            "WHERE ingest.conversations.type = EXCLUDED.type RETURNING id",
            (room, kind, title, knowledge),
        ).fetchone()
        if row is None:
            raise ValueError("Conversation type conflicts with existing setting")
        identifier = UUID(str(row["id"]))
        audit.append(transaction, "conversation.enabled", identifier, knowledge=knowledge)
        return identifier

    def _auto_enable(
        self,
        connection: psycopg.Connection[DictRow],
        address: Any,
        envelope: Json,
        group: object,
    ) -> UUID | None:
        """Add this chat if the owner switches on every chat at its first message."""
        if isinstance(group, dict):
            name = group.get("groupName")
        else:  # The envelope names the sender, who for the owner's own message is the owner.
            name = None if address.from_me else envelope.get("sourceName")
        if isinstance(name, str):
            # A lone surrogate cannot be sent to the database and would lose the message.
            name = name.encode("utf-8", "replace").decode("utf-8")
        row = connection.execute(
            "SELECT ingest.auto_enable_chat(%s, %s, %s) AS id",
            (
                address.conversation_type,
                address.external_id,
                name.replace("\x00", "") if isinstance(name, str) else "",
            ),
        ).fetchone()
        return None if row is None or row["id"] is None else UUID(str(row["id"]))

    @staticmethod
    def _name_new_chat(
        connection: psycopg.Connection[DictRow],
        configured: list[DictRow],
        conversation: UUID,
        address: Any,
        envelope: Json,
    ) -> None:
        """A chat the owner started has no name until the other person writes."""
        name = envelope.get("sourceName")
        if isinstance(name, str):
            name = name.encode("utf-8", "replace").decode("utf-8")
        if (
            address.conversation_type != "direct"
            or address.from_me
            or not isinstance(name, str)
            or not name.replace("\x00", "")
            or not any(
                row["id"] == conversation and row.get("title") == NEW_CHAT for row in configured
            )
        ):
            return
        connection.execute(
            "UPDATE ingest.conversations SET title = %s WHERE id = %s AND title = %s",
            (name.replace("\x00", "")[:200], conversation, NEW_CHAT),
        )

    @staticmethod
    def _name_person(
        connection: psycopg.Connection[DictRow], identity: UUID | None, name: object
    ) -> None:
        """Name someone the owner wrote to first, once they write."""
        if isinstance(name, str):
            # A lone surrogate cannot be sent to the database and would stop the whole stream.
            name = name.encode("utf-8", "replace").decode("utf-8")
        if isinstance(name, str) and name.replace("\x00", ""):
            connection.execute(
                "UPDATE ingest.contacts SET display_name = %s "
                "WHERE display_name = 'Signal contact' AND id = "
                "(SELECT contact_id FROM ingest.identities WHERE id = %s)",
                (name.replace("\x00", "")[:200], identity),
            )

    def new_chats_enabled(self) -> bool:
        with self._connect() as connection:
            return connection.execute("SELECT 1 FROM ingest.auto_enable").fetchone() is not None

    def set_new_chats(self, on: bool, *, transaction: psycopg.Connection[DictRow]) -> None:
        changed = transaction.execute(
            "INSERT INTO ingest.auto_enable DEFAULT VALUES ON CONFLICT DO NOTHING RETURNING one"
            if on
            else "DELETE FROM ingest.auto_enable RETURNING one"
        ).fetchone()
        if changed is not None:
            audit.append(transaction, "settings.new_chats", None, enabled=on)

    def disable(
        self, conversation: UUID, *, transaction: psycopg.Connection[DictRow] | None = None
    ) -> bool:
        with nullcontext(transaction) if transaction is not None else self._connect() as connection:
            row = connection.execute(
                "UPDATE ingest.conversations SET enabled = false, disabled_at = now() "
                "WHERE id = %s AND enabled RETURNING id",
                (conversation,),
            ).fetchone()
            if row is None:
                return False
            audit.append(connection, "conversation.disabled", conversation)
            return True

    def ingest(self, envelope: Json) -> UUID | None:
        candidate = message_address(envelope, self._owner)
        if candidate is None:
            return None
        address, payload, edit_target = candidate
        group = payload.get("groupInfo")
        if isinstance(group, dict) and group.get("type") != "DELIVER":
            return None
        event = (
            None
            if edit_target is not None
            else message_action(
                payload,
                author=address.author_aci,
                group=address.conversation_type == "group",
            )
        )
        # A disabled conversation still takes deletions, and the edit times they may name.
        mutation = isinstance(event, Deletion) or edit_target is not None
        with self._connect() as connection:
            configured = connection.execute(
                "SELECT id, external_id, type, title FROM ingest.conversations "
                "WHERE channel = 'signal' AND (enabled OR %s) "
                # One more row while the owner switches on new chats. Asked here, so that an
                # unknown sender's identity goes to the database only then.
                "UNION ALL SELECT NULL, NULL, 'new-chats', NULL FROM ingest.auto_enable",
                (mutation,),
            ).fetchall()
            known = next(
                (
                    row["id"]
                    for row in configured
                    if row["external_id"] == address.external_id
                    and row["type"] == address.conversation_type
                ),
                None,
            )
            if (
                known is None
                and any(row["type"] == "new-chats" for row in configured)
                and not mutation
                and event is None
                and message_content(payload)
            ):
                known = self._auto_enable(connection, address, envelope, group)
            if known is None:
                return None
            allowed = connection.execute(
                "SELECT id, enabled FROM ingest.conversations "
                "WHERE id = %s AND (enabled OR %s) FOR UPDATE",
                (known, mutation),
            ).fetchone()
            if allowed is None:
                return None
            conversation = UUID(str(allowed["id"]))
            self._name_new_chat(connection, configured, conversation, address, envelope)
            try:
                if isinstance(event, Deletion):
                    if mutation_timestamp(envelope, payload, event.target_timestamp) is None:
                        return None
                    # v0.14.11 authorizes inbound admin deletes before emitting
                    # its group envelope. A sent sync transcript lacks that check.
                    if "adminDelete" in payload and "syncMessage" in envelope:
                        return None
                    return self._delete(connection, conversation, event, bool(allowed["enabled"]))
                if isinstance(event, Reaction):
                    return self._react(connection, conversation, address, envelope, payload, event)
                if edit_target is not None:
                    sent = mutation_timestamp(envelope, payload, edit_target)
                    if sent is None or sent <= edit_target:
                        return None
                    return self._edit(
                        connection,
                        conversation,
                        address.author_aci,
                        edit_target,
                        sent,
                        edit_body(payload),
                        bool(allowed["enabled"]),
                    )
                return self._save_message(
                    connection,
                    conversation,
                    address,
                    envelope,
                    payload,
                )
            except AmbiguousTarget:
                return None

    def _save_message(
        self,
        connection: psycopg.Connection[DictRow],
        conversation: UUID,
        address: Address,
        envelope: Json,
        payload: Json,
    ) -> UUID | None:
        content = message_content(payload)
        sent = timestamp(payload.get("timestamp"))
        if content is None or sent is None:
            return None
        if self._deleted(connection, conversation, address.author_aci, sent):
            return None

        message = uuid4()
        ciphertext = self._protector.protect("message", message, content.body)
        identity = (
            None
            if address.from_me
            else resolve_identity(
                connection,
                address.author_aci,
                envelope.get("sourceName"),
                protector=self._protector,
                number=envelope.get("sourceNumber"),
                observed_at_ms=sent,
            )
        )
        if address.from_me and address.conversation_type == "direct":
            # Someone the owner wrote to is a person even before they answer.
            recipient = resolve_identity(
                connection, address.external_id, None, protector=self._protector
            )
            # The chat may already be named, by the owner's contacts at the time it was enabled.
            connection.execute(
                "UPDATE ingest.contacts contact SET display_name = chat.title "
                "FROM ingest.identities identity, ingest.conversations chat "
                "WHERE identity.id = %s AND contact.id = identity.contact_id AND chat.id = %s "
                "AND contact.display_name = 'Signal contact' AND chat.title NOT IN ('', %s)",
                (recipient, conversation, NEW_CHAT),
            )
        elif not address.from_me:
            self._name_person(connection, identity, envelope.get("sourceName"))
        quote_author, quote_time = self._quote(connection, conversation, payload.get("quote"))
        mentions = payload.get("mentions")
        mentions_me = isinstance(mentions, list) and any(
            isinstance(mention, dict) and mention.get("uuid") == self._owner for mention in mentions
        )
        timer = payload.get("expiresInSeconds")
        expires = timer if type(timer) is int and 0 < timer <= 2_147_483_647 else None
        row = connection.execute(
            "INSERT INTO ingest.messages (id, conversation_id, channel, from_me, "
            "author_identity_id, "
            "author_key, sent_ts_ms, sent_at, kind, body_enc, key_version, quote_author_key, "
            "quote_ts_ms, quote_lost, mentions_me, expires_in_seconds, writer_revision) "
            "VALUES (%s, %s, 'signal', %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 4) "
            "ON CONFLICT (conversation_id, author_key, sent_ts_ms, dedupe_ordinal) "
            "DO NOTHING RETURNING id",
            (
                message,
                conversation,
                address.from_me,
                identity,
                str(identity or "me"),
                sent,
                EPOCH + timedelta(milliseconds=sent),
                content.kind,
                ciphertext,
                self._protector.key_version,
                quote_author,
                quote_time,
                quote_author is None and payload.get("quote") is not None,
                mentions_me,
                expires,
            ),
        ).fetchone()
        if row is None:
            return None
        for metadata in content.attachments:
            attachment = uuid4()
            encrypted_name = (
                self._protector.protect("filename", attachment, metadata.filename)
                if metadata.filename is not None
                else None
            )
            connection.execute(
                "INSERT INTO ingest.attachments "
                "(id, message_id, content_type, size_bytes, is_voice_note, "
                "filename_enc, key_version) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                (
                    attachment,
                    message,
                    metadata.content_type,
                    metadata.size,
                    metadata.voice_note,
                    encrypted_name,
                    self._protector.key_version,
                ),
            )
        append_event(connection, "message.created", conversation, message)
        return message

    @staticmethod
    def _original(
        connection: psycopg.Connection[DictRow], conversation: UUID, author: str, sent: int
    ) -> int:
        """The time of the message that `sent` names, which may be the time of one of its edits."""
        row = connection.execute(
            ORIGINAL, {"conversation": conversation, "author": author, "sent": sent}
        ).fetchone()
        return sent if row is None else int(row["ts"])

    @staticmethod
    def _deleted(
        connection: psycopg.Connection[DictRow], conversation: UUID, author: str, sent: int
    ) -> bool:
        """Whether a delete named the message sent at `sent`, or any edit of it."""
        row = connection.execute(
            DELETED, {"conversation": conversation, "author": author, "sent": sent}
        ).fetchone()
        return row is not None and bool(row["deleted"])

    @staticmethod
    def _bury(
        connection: psycopg.Connection[DictRow], conversation: UUID, author: str, sent: int
    ) -> None:
        connection.execute(
            "INSERT INTO ingest.tombstones (conversation_id, author_aci, sent_ts_ms) "
            "VALUES (%s, %s, %s) ON CONFLICT DO NOTHING",
            (conversation, author, sent),
        )

    def _target(
        self,
        connection: psycopg.Connection[DictRow],
        conversation: UUID,
        author: str,
        sent: int,
    ) -> Target | None:
        original = self._original(connection, conversation, author, sent)
        rows = connection.execute(
            "SELECT m.id, m.from_me, m.author_key, m.erased_at, m.erased_reason, m.kind, "
            "i.value AS aci "
            "FROM ingest.messages m LEFT JOIN ingest.identities i ON i.id = m.author_identity_id "
            "WHERE conversation_id = %s AND sent_ts_ms = %s",
            (conversation, original),
        ).fetchall()
        matching = [
            row for row in rows if author == (self._owner if row["from_me"] else row["aci"])
        ]
        if len(matching) > 1:
            raise AmbiguousTarget
        if not matching:
            return None
        row = matching[0]
        return Target(
            UUID(str(row["id"])),
            row["author_key"],
            row["erased_at"] is not None,
            deleted_for_everyone(row),
            row["kind"],
            original,
        )

    def _delete(
        self,
        connection: psycopg.Connection[DictRow],
        conversation: UUID,
        event: Deletion,
        enabled: bool,
    ) -> UUID | None:
        author = aci(event.target_author)
        if author is None:
            return None
        target = self._target(connection, conversation, author, event.target_timestamp)
        if enabled:
            # Both times: the one named may be an edit that has not arrived yet.
            original = self._original(connection, conversation, author, event.target_timestamp)
            for sent in {event.target_timestamp, original}:
                self._bury(connection, conversation, author, sent)
        if target is None or target.deleted:
            return None
        self._erase(connection, conversation, target.id, target.author_key, target.sent)
        return target.id

    @staticmethod
    def _erase(
        connection: psycopg.Connection[DictRow],
        conversation: UUID,
        message: UUID,
        author_key: str,
        sent: int,
    ) -> None:
        """Remove a body and everything that repeats it, and announce the erasure."""
        connection.execute(
            "UPDATE ingest.messages SET body_enc = NULL, erased_at = now(), "
            "erased_reason = 'remote', "
            "quote_author_key = NULL, quote_ts_ms = NULL WHERE id = %s",
            (message,),
        )
        connection.execute("DELETE FROM ingest.attachments WHERE message_id = %s", (message,))
        connection.execute("DELETE FROM ingest.reactions WHERE message_id = %s", (message,))
        dependents = connection.execute(
            "UPDATE ingest.messages SET quote_author_key = NULL, quote_ts_ms = NULL, "
            "quote_lost = true WHERE conversation_id = %s AND quote_author_key = %s "
            "AND quote_ts_ms = %s RETURNING id",
            (conversation, author_key, sent),
        ).fetchall()
        append_event(connection, "message.erased", conversation, message)
        for dependent in dependents:
            append_event(connection, "message.quote_erased", conversation, dependent["id"])

    def _edit(
        self,
        connection: psycopg.Connection[DictRow],
        conversation: UUID,
        author: str,
        target_sent: int,
        edit_sent: int,
        body: str | None,
        enabled: bool,
    ) -> UUID | None:
        """Remember the edit's time, then apply its body, or the delete that already named it.

        The time is kept even when the body is refused or has expired, because a delete can name
        it later. A disabled conversation keeps it only for a message that is already stored.
        """
        original = self._original(connection, conversation, author, target_sent)
        target = self._target(connection, conversation, author, original)
        if not enabled and target is None:
            return None
        connection.execute(
            "INSERT INTO ingest.edit_timestamps "
            "(conversation_id, author_aci, edit_ts_ms, target_ts_ms) "
            "VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING",
            (conversation, author, edit_sent, target_sent),
        )
        if self._deleted(connection, conversation, author, original):
            if enabled:
                self._bury(connection, conversation, author, original)
            if target is None or target.deleted:
                return None
            self._erase(connection, conversation, target.id, target.author_key, target.sent)
            return target.id
        if (
            not enabled
            or body is None
            or target is None
            or target.erased
            or target.kind not in {"text", "attachment"}
            or (target.kind == "text" and not body)
        ):
            return None
        changed = self._replace_body(connection, conversation, target.id, edit_sent, body)
        return target.id if changed else None

    def _replace_body(
        self,
        connection: psycopg.Connection[DictRow],
        conversation: UUID,
        message: UUID,
        edit_sent: int,
        body: str,
    ) -> bool:
        """Store an edit unless a later one is already there."""
        edited_at = EPOCH + timedelta(milliseconds=edit_sent)
        changed = connection.execute(
            "UPDATE ingest.messages SET body_enc = %s, key_version = %s, edited_at = %s "
            "WHERE id = %s AND (edited_at IS NULL OR edited_at < %s) RETURNING id",
            (
                self._protector.protect("message", message, body),
                self._protector.key_version,
                edited_at,
                message,
                edited_at,
            ),
        ).fetchone()
        if changed is None:
            return False
        append_event(connection, "message.edited", conversation, message)
        return True

    def _react(
        self,
        connection: psycopg.Connection[DictRow],
        conversation: UUID,
        address: Address,
        envelope: Json,
        payload: Json,
        event: Reaction,
    ) -> UUID | None:
        author = aci(event.target_author)
        sent = mutation_timestamp(envelope, payload, event.target_timestamp)
        if author is None or sent is None:
            return None
        target = self._target(connection, conversation, author, event.target_timestamp)
        if target is None or target.erased:
            return None
        actor = (
            "me"
            if address.from_me
            else str(
                resolve_identity(
                    connection,
                    address.author_aci,
                    envelope.get("sourceName"),
                    protector=self._protector,
                ),
            )
        )
        reacted_at = EPOCH + timedelta(milliseconds=sent)
        result = connection.execute(
            "INSERT INTO ingest.reactions (message_id, author_key, emoji, reacted_at, removed) "
            "VALUES (%s, %s, %s, %s, %s) ON CONFLICT (message_id, author_key) DO UPDATE "
            "SET emoji = EXCLUDED.emoji, reacted_at = EXCLUDED.reacted_at, "
            "removed = EXCLUDED.removed "
            "WHERE ingest.reactions.reacted_at < EXCLUDED.reacted_at OR "
            "(ingest.reactions.reacted_at = EXCLUDED.reacted_at AND EXCLUDED.removed "
            "AND NOT ingest.reactions.removed) RETURNING message_id",
            (target.id, actor, event.emoji, reacted_at, event.remove),
        )
        if result.fetchone() is None:
            return None
        append_event(connection, "message.reacted", conversation, target.id)
        return target.id

    def _quote(
        self,
        connection: psycopg.Connection[DictRow],
        conversation: UUID,
        quote: object,
    ) -> tuple[str | None, int | None]:
        if not isinstance(quote, dict):
            return None, None
        author = aci(quote.get("authorUuid"))
        sent = timestamp(quote.get("id"))
        if author is None or sent is None:
            return None, None
        sent = self._original(connection, conversation, author, sent)
        rows = connection.execute(
            "SELECT m.author_key, i.value AS aci FROM ingest.messages m "
            "LEFT JOIN ingest.identities i ON i.id = m.author_identity_id "
            "WHERE conversation_id = %s AND sent_ts_ms = %s "
            "AND (erased_at IS NULL OR erased_reason = 'retention')",
            (conversation, sent),
        ).fetchall()
        for row in rows:
            if author == (self._owner if row["author_key"] == "me" else row["aci"]):
                return str(row["author_key"]), sent
        return None, None

    def set_knowledge(
        self,
        conversation: UUID,
        enabled: bool,
        *,
        transaction: psycopg.Connection[DictRow] | None = None,
    ) -> bool:
        with nullcontext(transaction) if transaction is not None else self._connect() as connection:
            row = connection.execute(
                "UPDATE ingest.conversations SET knowledge_enabled = %s "
                "WHERE id = %s AND enabled RETURNING id",
                (enabled, conversation),
            ).fetchone()
            if row is None:
                return False
            audit.append(connection, "conversation.knowledge_set", conversation, knowledge=enabled)
            return True

    def configured_conversations(self) -> list[dict[str, Any]]:
        with self._connect() as connection:
            return connection.execute(
                "SELECT id, channel, external_id, type, title, enabled, knowledge_enabled "
                "FROM ingest.conversations WHERE NOT purging ORDER BY title, id"
            ).fetchall()

    def conversation_policy(self, conversation: UUID) -> dict[str, Any] | None:
        with self._connect() as connection:
            return connection.execute(
                "SELECT channel, type, knowledge_enabled FROM ingest.conversations "
                "WHERE id = %s AND enabled",
                (conversation,),
            ).fetchone()

    def events(self, after: int, limit: int) -> list[dict[str, Any]]:
        with self._connect() as connection:
            return connection.execute(
                "SELECT e.seq, CASE WHEN e.type = 'message.edited' AND NOT c.enabled "
                "THEN 'message.correction_invalidated' ELSE e.type END AS type, "
                "e.conversation_id, e.message_id, e.contact_id, e.created_at "
                "FROM ingest.events e JOIN ingest.conversations c ON c.id = e.conversation_id "
                "WHERE e.seq > %s AND (c.enabled OR "
                "e.type IN ('message.erased', 'message.quote_erased', 'message.expired', "
                "'message.edited')) "
                "ORDER BY e.seq LIMIT %s",
                (after, limit),
            ).fetchall()

    def messages(
        self,
        conversation: UUID,
        limit: int,
        *,
        only: UUID | None = None,
        transaction: psycopg.Connection[DictRow] | None = None,
    ) -> list[dict[str, Any]] | None:
        with nullcontext(transaction) if transaction is not None else self._connect() as connection:
            row = connection.execute(
                "SELECT id FROM ingest.conversations WHERE id = %s AND enabled FOR SHARE",
                (conversation,),
            ).fetchone()
            if row is None:
                return None
            records = connection.execute(
                sql.SQL(
                    "SELECT {} FROM ingest.messages WHERE conversation_id = %s "
                    "AND (%s::uuid IS NULL OR "
                    "(id = %s AND erased_reason IS DISTINCT FROM 'remote')) "
                    "ORDER BY sent_ts_ms DESC, id DESC LIMIT %s"
                ).format(MESSAGE_COLUMNS),
                (conversation, only, only, limit),
            ).fetchall()
            return self._decoded_messages(list(reversed(records)))

    def extraction_window(self, conversation: UUID, ids: list[UUID]) -> dict[str, Any] | None:
        if not 1 <= len(ids) <= 30 or len(set(ids)) != len(ids):
            raise ValueError("An extraction window needs 1–30 distinct message IDs")
        with self._connect() as connection:
            connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            scope = connection.execute(
                "SELECT channel, type, knowledge_enabled, knowledge_generation, "
                "statement_timestamp() AS captured_at "
                "FROM ingest.conversations WHERE id = %s AND enabled",
                (conversation,),
            ).fetchone()
            if scope is None:
                return None
            # In UTC, because Python subtracts hours from the wall clock of the session's zone.
            captured_at = scope.pop("captured_at").astimezone(UTC)
            generation = scope.pop("knowledge_generation")
            fresh = connection.execute(
                sql.SQL(
                    "SELECT {} FROM ingest.messages WHERE conversation_id = %s "
                    "AND body_enc IS NOT NULL AND id = ANY(%s) ORDER BY sent_ts_ms, id"
                ).format(MESSAGE_COLUMNS),
                (conversation, ids),
            ).fetchall()
            if len(fresh) != len(ids):
                return None
            new_messages = self._decoded_messages(fresh)
            if any(not message["text"] for message in new_messages):
                return None
            first = fresh[0]
            context = connection.execute(
                sql.SQL(
                    "SELECT {} FROM ingest.messages "
                    "WHERE conversation_id = %s AND (sent_ts_ms, id) < (%s, %s) "
                    "AND body_enc IS NOT NULL AND sent_at >= %s "
                    "ORDER BY sent_ts_ms DESC, id DESC LIMIT 40"
                ).format(MESSAGE_COLUMNS),
                (
                    conversation,
                    first["sent_ts_ms"],
                    first["id"],
                    captured_at - timedelta(hours=72),
                ),
            ).fetchall()
            prior = [
                message
                for message in self._decoded_messages(context)
                if message["text"] and len(message["text"]) <= MAX_WINDOW_BODY_CHARS
            ][:20]
            messages = [*reversed(prior), *new_messages]
            quote_targets = self._window_quotes(connection, conversation, messages)
            oversized_ids = []
            for message in new_messages:
                if len(message["text"]) > MAX_WINDOW_BODY_CHARS:
                    oversized_ids.append(message["id"])
                    message["text"] = None
            # Named even when only the owner has written lately, so their request is not lost.
            peer = connection.execute(
                "SELECT identity.id FROM ingest.identities identity "
                "JOIN ingest.conversations conversation "
                "ON conversation.channel = identity.channel "
                "AND conversation.external_id = identity.value "
                "WHERE conversation.id = %s AND conversation.type = 'direct' "
                "AND identity.kind = 'aci'",
                (conversation,),
            ).fetchone()
            return {
                "peer": None if peer is None else peer["id"],
                "conversation_id": conversation,
                "captured_at": captured_at,
                "knowledge_generation": generation,
                "policy": scope,
                "messages": messages,
                "quote_targets": quote_targets,
                "oversized_ids": oversized_ids,
            }

    @staticmethod
    def _window_quotes(
        connection: psycopg.Connection[DictRow],
        conversation: UUID,
        messages: list[dict[str, Any]],
    ) -> dict[UUID, UUID]:
        included = {message["id"] for message in messages}
        resolved: dict[UUID, UUID] = {}
        for message in messages:
            author, target_ts = message["quote_author_key"], message["quote_ts_ms"]
            if author is None or target_ts is None or target_ts >= message["sent_ts_ms"]:
                continue
            matches = connection.execute(
                "SELECT id FROM ingest.messages "
                "WHERE conversation_id = %s AND author_key = %s AND sent_ts_ms = %s LIMIT 2",
                (conversation, author, target_ts),
            ).fetchall()
            if len(matches) == 1 and matches[0]["id"] in included:
                resolved[message["id"]] = matches[0]["id"]
        return resolved

    def _decoded_messages(self, records: list[DictRow]) -> list[dict[str, Any]]:
        for record in records:
            blob = record.pop("body_enc")
            version = record.pop("key_version")
            record["text"] = (
                None
                if blob is None
                else self._protector.reveal("message", record["id"], blob, key_version=version)
            )
        return records
