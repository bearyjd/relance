"""Transactional default-deny storage for enabled Signal conversations."""

import asyncio
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import psycopg
from psycopg.rows import DictRow, dict_row

from relance.db.fields import FieldProtector

from .envelope import Address, ConversationType, Json, aci, message_address
from .identity import resolve_identity

EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
MAX_TS = 253402300799999


def timestamp(value: object) -> int | None:
    return value if type(value) is int and 0 < value <= MAX_TS else None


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


class IngestStore:
    def __init__(self, database_url: str, protector: FieldProtector, owner: UUID) -> None:
        self._database_url = database_url
        self._protector = protector
        self._owner = str(owner)

    def _connect(self) -> psycopg.Connection[DictRow]:
        return psycopg.connect(
            self._database_url,
            row_factory=dict_row,
            connect_timeout=3,
            options="-c statement_timeout=5000",
            tcp_user_timeout=5000,
            keepalives_idle=5,
            keepalives_interval=2,
            keepalives_count=2,
        )

    def ready(self) -> bool:
        try:
            with self._connect() as connection:
                connection.execute("SELECT 1 FROM ingest.conversations LIMIT 0")
        except psycopg.Error:
            return False
        return True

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
                        "bool_and(COALESCE(has_table_privilege(to_regclass(relation), privilege), "
                        "false)) FROM (VALUES "
                        "('ingest.conversations', 'SELECT'), ('ingest.conversations', 'UPDATE'), "
                        "('ingest.contacts', 'INSERT'), ('ingest.identities', 'SELECT'), "
                        "('ingest.identities', 'UPDATE'), ('ingest.identities', 'INSERT'), "
                        "('ingest.messages', 'SELECT'), ('ingest.messages', 'INSERT'), "
                        "('ingest.events', 'INSERT'), ('ingest.signal_numbers', 'SELECT'), "
                        "('ingest.signal_numbers', 'INSERT'), ('ingest.signal_numbers', 'UPDATE')) "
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
            return UUID(str(row["id"]))

    def disable(
        self, conversation: UUID, *, transaction: psycopg.Connection[DictRow] | None = None
    ) -> bool:
        with nullcontext(transaction) if transaction is not None else self._connect() as connection:
            row = connection.execute(
                "UPDATE ingest.conversations SET enabled = false, disabled_at = now() "
                "WHERE channel = 'signal' AND id = %s AND enabled RETURNING id",
                (conversation,),
            ).fetchone()
            return row is not None

    def ingest(self, envelope: Json) -> UUID | None:
        candidate = message_address(envelope, self._owner)
        if candidate is None:
            return None
        address, payload = candidate
        with self._connect() as connection:
            enabled = connection.execute(
                "SELECT id, external_id, type FROM ingest.conversations "
                "WHERE channel = 'signal' AND enabled"
            ).fetchall()
            known = next(
                (
                    row["id"]
                    for row in enabled
                    if row["external_id"] == address.external_id
                    and row["type"] == address.conversation_type
                ),
                None,
            )
            if known is None:
                return None
            # Concurrent disable is serialized against this write. Only an ID already
            # stored by the owner reaches SQL parameters, even on the rejected path.
            allowed = connection.execute(
                "SELECT id FROM ingest.conversations WHERE id = %s AND enabled FOR UPDATE",
                (known,),
            ).fetchone()
            if allowed is None:
                return None
            return self._ingest_text(
                connection, UUID(str(allowed["id"])), address, envelope, payload
            )

    def _ingest_text(
        self,
        connection: psycopg.Connection[DictRow],
        conversation: UUID,
        address: Address,
        envelope: Json,
        payload: Json,
    ) -> UUID | None:
        body = payload.get("message")
        sent = timestamp(payload.get("timestamp"))
        if (
            not isinstance(body, str)
            or not body
            or sent is None
            or payload.get("viewOnce", False) is not False
        ):
            return None
        group = payload.get("groupInfo")
        if isinstance(group, dict) and group.get("type") != "DELIVER":
            return None
        if payload.get("attachments", []) != [] or payload.get("contacts", []) != []:
            return None
        if payload.keys() - {
            "timestamp",
            "message",
            "expiresInSeconds",
            "viewOnce",
            "groupInfo",
            "quote",
            "mentions",
            "previews",
            "textStyles",
            "hasProfileKey",
            "destination",
            "destinationNumber",
            "destinationUuid",
        }:
            return None

        message = uuid4()
        ciphertext = self._protector.protect("message", message, body)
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
            "quote_ts_ms, mentions_me, expires_in_seconds) "
            "VALUES (%s, %s, 'signal', %s, %s, %s, %s, %s, 'text', %s, %s, %s, %s, %s, %s) "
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
                ciphertext,
                self._protector.key_version,
                quote_author,
                quote_time,
                mentions_me,
                expires,
            ),
        ).fetchone()
        if row is None:
            return None
        append_event(connection, "message.created", conversation, message)
        return message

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
        rows = connection.execute(
            "SELECT m.author_key, i.value AS aci FROM ingest.messages m "
            "LEFT JOIN ingest.identities i ON i.id = m.author_identity_id "
            "WHERE conversation_id = %s AND sent_ts_ms = %s AND erased_at IS NULL",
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
                "WHERE channel = 'signal' AND id = %s AND enabled RETURNING id",
                (enabled, conversation),
            ).fetchone()
            return row is not None

    def configured_conversations(self) -> list[dict[str, Any]]:
        with self._connect() as connection:
            return connection.execute(
                "SELECT id, external_id, type, title, enabled, knowledge_enabled "
                "FROM ingest.conversations WHERE channel = 'signal' ORDER BY title, id"
            ).fetchall()

    def events(self, after: int, limit: int) -> list[dict[str, Any]]:
        with self._connect() as connection:
            return connection.execute(
                "SELECT e.seq, e.type, e.conversation_id, e.message_id, e.contact_id, e.created_at "
                "FROM ingest.events e JOIN ingest.conversations c ON c.id = e.conversation_id "
                "WHERE e.seq > %s AND c.enabled ORDER BY e.seq LIMIT %s",
                (after, limit),
            ).fetchall()

    def messages(self, conversation: UUID, limit: int) -> list[dict[str, Any]] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT id FROM ingest.conversations WHERE id = %s AND enabled FOR SHARE",
                (conversation,),
            ).fetchone()
            if row is None:
                return None
            records = connection.execute(
                "SELECT id, from_me, author_key, sent_at, sent_ts_ms, kind, body_enc, key_version, "
                "quote_author_key, quote_ts_ms, mentions_me, expires_in_seconds "
                "FROM ingest.messages WHERE conversation_id = %s "
                "ORDER BY sent_ts_ms DESC, id DESC LIMIT %s",
                (conversation, limit),
            ).fetchall()
            for record in records:
                blob = record.pop("body_enc")
                version = record.pop("key_version")
                record["text"] = (
                    None
                    if blob is None
                    else self._protector.reveal(
                        "message",
                        record["id"],
                        blob,
                        key_version=version,
                    )
                )
            return list(reversed(records))
