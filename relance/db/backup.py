"""Encrypted backups of the whole database, their rotation, and a restore into an empty one.

A backup is one age file holding rows only. The schema, its functions and their revoked rights
come from the migrations, so a restore runs nothing that the file contains. The field key is not
in it: the file only names the key by the digest that binds the database to it.
"""

import hashlib
import io
import json
import os
import re
from collections.abc import Generator, Iterator, Mapping
from contextlib import ExitStack, closing, suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, BinaryIO

import psycopg
import pyrage
from alembic.util import CommandError
from psycopg import sql
from pyrage import x25519
from sqlalchemy.engine import Connection
from sqlalchemy.exc import SQLAlchemyError

from relance.db.limits import LIMITS
from relance.db.migrate import LOCK, migrate, upgrade

KEEP = timedelta(days=14)
FORMAT = 1
STAMP = "%Y%m%dT%H%M%SZ"
# Gives a new database its own ID. The field key cannot tell databases apart: its volume outlives
# a lost database, and the empty one that follows must not rotate away the backups of the first.
# The ID is in every backup, so a restored database goes on rotating the ones it came from.
IDENTIFY = (
    "INSERT INTO core.settings (key, value) "
    "VALUES ('database_id', to_jsonb(gen_random_uuid())) ON CONFLICT (key) DO NOTHING"
)
# Asks the vault to remove the notes this database does not know. It belongs to no note.
SWEEP = (
    "INSERT INTO knowledge.sink_deliveries (note_id, sink, op) "
    "VALUES ('00000000-0000-0000-0000-000000000000', 'vault', 'sweep')"
)
# The time, the start of the database's ID, and the start of the file's own digest.
NAME = re.compile(r"relance-(\d{8}T\d{6}Z)-([0-9a-f]{8})(?:-([0-9a-f]{16})\.age|\.partial)")
# Sign-ins must not come back. Unlogged tables, which hold unsent drafts, are left out as well.
LEFT_OUT = ["core.web_sessions", "public.alembic_version"]
# How values are written as text, the same on both sides.
PLAIN = {"datestyle": "ISO, MDY", "timezone": "UTC", "client_encoding": "UTF8"}
Layout = list[tuple[str, str, list[str]]]


class BackupError(Exception):
    """Says what went wrong in fixed words, never with a value or a driver's message."""


def layout(connection: psycopg.Connection[Any]) -> Layout:
    """Every table with rows to keep, and its columns."""
    return connection.execute(
        "SELECT n.nspname::text, c.relname::text, array_agg(a.attname::text ORDER BY a.attnum) "
        "FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
        "JOIN pg_catalog.pg_attribute a ON a.attrelid = c.oid "
        "WHERE c.relkind IN ('r', 'p') AND NOT c.relispartition AND c.relpersistence = 'p' "
        "AND n.nspname !~ '^pg_' AND n.nspname <> 'information_schema' "
        "AND n.nspname || '.' || c.relname <> ALL(%s) "
        "AND a.attnum > 0 AND NOT a.attisdropped AND a.attgenerated = '' "
        "GROUP BY 1, 2 ORDER BY 1, 2",
        (LEFT_OUT,),
    ).fetchall()


def sequences(connection: psycopg.Connection[Any]) -> list[tuple[str, str]]:
    return connection.execute(
        "SELECT schemaname::text, sequencename::text FROM pg_catalog.pg_sequences ORDER BY 1, 2"
    ).fetchall()


def copy_statement(table: tuple[str, str, list[str]], direction: str) -> sql.Composed:
    space, name, columns = table
    return sql.SQL("COPY {} ({}) {}").format(
        sql.Identifier(space, name),
        sql.SQL(", ").join(map(sql.Identifier, columns)),
        sql.SQL("TO STDOUT" if direction == "out" else "FROM STDIN"),
    )


# ---------------------------------------------------------------- the content


def frame(data: bytes) -> bytes:
    return len(data).to_bytes(4, "big") + data


def dump(connection: psycopg.Connection[Any]) -> Generator[bytes]:
    """The database at one moment: a header, each table's rows, and the sequences."""
    # Taken before the snapshot, so that no upgrade can change a table halfway through.
    connection.execute("SELECT pg_catalog.pg_advisory_lock_shared(%s, %s)", LOCK)
    with connection.transaction():
        connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        row = connection.execute("SELECT version_num FROM public.alembic_version").fetchone()
        tables = layout(connection)
        header = {"format": FORMAT, "revision": row and row[0], "tables": tables}
        yield frame(json.dumps(header).encode())
        for table in tables:
            with connection.cursor().copy(copy_statement(table, "out")) as copy:
                for data in copy:
                    yield frame(bytes(data))
            yield frame(b"")
        counters = []
        for name in sequences(connection):
            statement = sql.SQL("SELECT last_value, is_called FROM {}").format(
                sql.Identifier(*name)
            )
            counters.append([*name, *(connection.execute(statement).fetchone() or ())])
        yield frame(json.dumps(counters).encode())


class Source(io.BufferedIOBase):
    """Reads from an iterator of bytes."""

    def __init__(self, pieces: Iterator[bytes]) -> None:
        self._pieces = pieces
        self._waiting = b""

    def read(self, size: int | None = -1, /) -> bytes:
        if not self._waiting:
            self._waiting = next(self._pieces, b"")
        end = len(self._waiting) if size is None or size < 0 else size
        taken, self._waiting = self._waiting[:end], self._waiting[end:]
        return taken


class Loader(io.BufferedIOBase):
    """Takes the content in pieces of any size, and builds the schema it was written with."""

    def __init__(self, target: Connection) -> None:
        self._target = target
        self._connection: Any = target.connection.driver_connection
        self._waiting = bytearray()
        self._tables: Layout | None = None  # those still to fill
        self._copying = ExitStack()
        self._copy: psycopg.Copy | None = None
        self.finished = False
        self.error: Exception | None = None

    def write(self, data: Any, /) -> int:
        if self.error is not None:
            raise self.error  # The decryption hands over what it still holds, even after a failure.
        self._waiting += data
        try:
            while not self.finished and len(self._waiting) >= 4:
                end = 4 + int.from_bytes(self._waiting[:4], "big")
                if len(self._waiting) < end:
                    break
                piece = bytes(self._waiting[4:end])
                del self._waiting[:end]
                self._take(piece)
            if self.finished and self._waiting:
                raise BackupError("The backup has an unknown format")
        except Exception as error:
            self.error = error  # The caller gets it through another library.
            raise
        return len(data)

    def stop(self) -> None:
        """End a table that was cut off, so that the connection can roll back."""
        error = BackupError("The backup is incomplete")
        with suppress(psycopg.Error, BackupError):
            self._copying.__exit__(BackupError, error, None)

    def _take(self, piece: bytes) -> None:
        if self._tables is None:
            self._begin(piece)
        elif self._copy is not None and piece:
            self._copy.write(piece)
        elif self._copy is not None:
            self._copying.close()
            self._next_table()
        else:
            self._count(piece)

    def _begin(self, piece: bytes) -> None:
        header = json.loads(piece)
        # A plain number only: Alembic also understands names such as "head".
        if header["format"] != FORMAT or not re.fullmatch(r"\d{4}", header["revision"]):
            raise BackupError("The backup has an unknown format")
        try:
            upgrade(self._target, header["revision"])
        except CommandError:
            raise BackupError("The backup was made by a newer version of Relance") from None
        self._tables = layout(self._connection)
        if [tuple(table) for table in header["tables"]] != self._tables:
            raise BackupError("The backup does not match the schema of its version")
        # Rows arrive as they were: no trigger may react to them, and none needs its parent yet.
        self._connection.execute("SET LOCAL session_replication_role = replica")
        # The migrations put a few rows in themselves.
        names = sql.SQL(", ").join(sql.Identifier(*table[:2]) for table in self._tables)
        self._connection.execute(sql.SQL("TRUNCATE {} CASCADE").format(names))
        self._next_table()

    def _next_table(self) -> None:
        self._copy = None
        if self._tables:
            statement = copy_statement(self._tables.pop(0), "in")
            self._copy = self._copying.enter_context(self._connection.cursor().copy(statement))

    def _count(self, piece: bytes) -> None:
        """Set the sequences, which come last."""
        self._connection.execute("SET LOCAL session_replication_role = origin")
        counters = json.loads(piece)
        if [(space, name) for space, name, *_ in counters] != sequences(self._connection):
            raise BackupError("The backup does not match the schema of its version")
        for space, name, last, called in counters:
            self._connection.execute(
                "SELECT pg_catalog.setval(format('%%I.%%I', %s::text, %s::text), %s, %s)",
                (space, name, last, called),
            )
        self.finished = True


# ---------------------------------------------------------------- making and rotating backups


def file_digest(path: Path) -> str:
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()[:16]


def sync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def create(url: str, directory: Path, recipient: str, now: datetime) -> tuple[str, int]:
    """Write one backup, then remove expired ones. Returns its name and how many were removed."""
    try:
        reader = x25519.Recipient.from_str(recipient.strip())
    except pyrage.RecipientError:
        raise BackupError("RELANCE_BACKUP_RECIPIENT must be an age public key (age1...)") from None
    try:
        # A large table takes longer than the usual limit for one statement.
        options = {**LIMITS, "options": "-c lock_timeout=30000"}
        with psycopg.connect(url, autocommit=True, **options) as connection:  # type: ignore[arg-type]
            for name, value in PLAIN.items():
                connection.execute("SELECT set_config(%s, %s, false)", (name, value))
            row = connection.execute(
                "SELECT (value #>> '{}')::uuid::text FROM core.settings WHERE key = 'database_id'"
            ).fetchone()
            if row is None:
                raise BackupError("The database has no ID yet. Start this version of Relance once")
            tag = row[0][:8]
            base = f"relance-{now.astimezone(UTC).strftime(STAMP)}-{tag}"
            partial = directory / f"{base}.partial"
            descriptor = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                with os.fdopen(descriptor, "wb") as output, closing(dump(connection)) as pieces:
                    pyrage.encrypt_io(Source(pieces), output, [reader])
                    output.flush()
                    os.fsync(output.fileno())
                final = directory / f"{base}-{file_digest(partial)}.age"
                partial.rename(final)
            except BaseException:
                partial.unlink(missing_ok=True)
                raise
        sync_directory(directory)
    except (psycopg.Error, pyrage.EncryptError, OSError):
        raise BackupError(
            "The backup failed, and no older one was removed. Check that the database runs and "
            "that the backup directory is writable and has space"
        ) from None
    try:
        return final.name, rotate(directory, tag, now)
    except OSError:
        raise BackupError("The backup is complete, but old ones could not be removed") from None


def rotate(directory: Path, tag: str, now: datetime) -> int:
    """Remove this database's backups older than KEEP, once a newer intact one exists.

    Only regular files whose whole name fits are looked at. Age comes from the name, because a
    copied file gets a new modification time.
    """
    complete: list[tuple[datetime, str, Path]] = []
    expired: list[Path] = []
    for entry in directory.iterdir():
        match = NAME.fullmatch(entry.name)
        if match is None or match[2] != tag or entry.is_symlink() or not entry.is_file():
            continue
        try:
            taken = datetime.strptime(match[1], STAMP).replace(tzinfo=UTC)
        except ValueError:
            continue
        if match[3] is not None:
            complete.append((taken, match[3], entry))
        elif taken < now - KEEP:
            expired.append(entry)  # Left behind by a run that was killed.
    complete.sort(reverse=True)
    intact = next((taken for taken, digest, path in complete if file_digest(path) == digest), None)
    if intact is not None:
        limit = min(now - KEEP, intact)
        expired += [path for taken, _, path in complete if taken < limit]
    for path in expired:
        path.unlink(missing_ok=True)
    sync_directory(directory)
    return len(expired)


# ---------------------------------------------------------------- restoring


def identities(text: str) -> list[x25519.Identity]:
    """Read an identity file as age-keygen writes it."""
    lines = [line.strip() for line in text.splitlines()]
    try:
        found = [x25519.Identity.from_str(line) for line in lines if line and line[0] != "#"]
    except pyrage.IdentityError:
        found = []
    if not found:
        raise BackupError("Give the age identity (AGE-SECRET-KEY-1...) on standard input")
    return found


def restore(
    url: str, file: BinaryIO, keys: list[x25519.Identity], binding: Mapping[str, str]
) -> None:
    """Fill an empty database in one transaction, and mark it isolated.

    A failure of any kind leaves the database empty.
    """

    def before(connection: Connection) -> None:
        if connection.exec_driver_sql(
            "SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_namespace WHERE nspname !~ '^pg_' "
            "AND nspname NOT IN ('information_schema', 'public')) OR EXISTS ("
            "SELECT 1 FROM pg_catalog.pg_class WHERE relnamespace = 'public'::regnamespace)"
        ).scalar():
            raise BackupError("The target database is not empty. Nothing was changed")
        for name, value in PLAIN.items():
            connection.exec_driver_sql("SELECT set_config(%s, %s, true)", (name, value))
        sink = Loader(connection)
        try:
            pyrage.decrypt_io(file, sink, keys)  # type: ignore[arg-type]
        except Exception:
            if isinstance(sink.error, BackupError):
                raise sink.error from None
            raise BackupError(
                "The backup cannot be opened: the identity does not match, or the file is damaged"
                if sink.error is None
                else "The backup's rows could not be stored"
            ) from None
        finally:
            sink.stop()
        if not sink.finished:
            raise BackupError("The backup is incomplete")
        saved = connection.exec_driver_sql(
            "SELECT value FROM core.settings WHERE key = 'compose_deployment'"
        ).scalar()
        if saved != binding:
            raise BackupError(
                "The field key, mode or owner is not the one this backup was made with"
            )
        # What was erased, purged or disabled after the backup is back. Until the owner releases
        # the copy, only the web page and the worker accept it, and it takes in no conversation.
        connection.exec_driver_sql(
            "UPDATE core.settings SET value = value || '{\"isolated\": true}' "
            "WHERE key = 'compose_deployment'"
        )
        connection.exec_driver_sql(
            "UPDATE ingest.conversations SET enabled = false, disabled_at = now() WHERE enabled"
        )

    def after(connection: Connection) -> None:
        # The vault volume may be newer than the backup. No purge ends before the sweep has.
        connection.exec_driver_sql(SWEEP)
        # A chat added and then disabled after the backup has no row here, so nothing would keep
        # it off. The owner switches new chats on again if they still want that. Done after
        # migration, which gives an older backup the table.
        connection.exec_driver_sql("DELETE FROM ingest.auto_enable")

    try:
        migrate(url, before=before, after=after)
    except (SQLAlchemyError, psycopg.Error):
        raise BackupError("The restore failed. The database was not changed") from None


def release(url: str) -> None:
    """Let every service use a restored database again."""
    try:
        with psycopg.connect(url, **LIMITS) as connection:
            row = connection.execute(
                "SELECT value ? 'isolated' FROM core.settings "
                "WHERE key = 'compose_deployment' FOR UPDATE"
            ).fetchone()
            if row is None or not row[0]:
                raise BackupError("This database is not an isolated restore")
            purging = connection.execute(
                "SELECT EXISTS (SELECT 1 FROM core.purges WHERE cleared_at IS NULL)"
            ).fetchone()
            if purging is None or purging[0]:
                raise BackupError("A purge is still running. Wait for the worker to finish it")
            connection.execute(
                "UPDATE core.settings SET value = value - 'isolated' "
                "WHERE key = 'compose_deployment'"
            )
    except psycopg.Error:
        raise BackupError("The database is unavailable. Nothing was released") from None
