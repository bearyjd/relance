"""Write approved notes to the Markdown vault and remove them again on retraction."""

import asyncio
import fcntl
import logging
import os
import re
import stat
import unicodedata
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import UUID

import psycopg
from fastapi import FastAPI
from psycopg.rows import dict_row

from relance.db.limits import LIMITS
from relance.logs import log_event
from relance.metrics import Sample
from relance.worker import BATCH, Job, Worker, enabled, job_app

logger = logging.getLogger(__name__)
DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
PARTIAL = re.compile(r"\.[0-9a-f-]{36}\.tmp")
ID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
# A name that write_note gives. The owner's own files may hold an ID in some other form.
WRITTEN = re.compile(rf"[a-z0-9]+(?:-[a-z0-9]+)*?-({ID})\.md")
MARKER = re.compile(rf"^relance_id:[ \t]*[\"']?({ID})[\"']?[ \t]*\r?$".encode(), re.MULTILINE)
# Only this much of a file is searched for the ID that marks it as a note.
MARKER_BYTES = 1 << 20
# Entities, not backslashes: some plugins match the raw text of a file, where `\<%` is still `<%`.
ACTIVE = re.compile(r"[!#$%&*+:<=>@\[\\\]^_`{|}~]")
# Control characters, and marks that reorder the text around them.
HIDDEN = re.compile(r"[\x00-\x1f\x7f-\x9f\u200e\u200f\u202a-\u202e\u2066-\u2069]")


@dataclass(frozen=True)
class Note:
    id: UUID
    person: bool
    subject: str
    body: str

    @property
    def folder(self) -> str:
        return "people" if self.person else "topics"

    @property
    def filename(self) -> str:
        plain = unicodedata.normalize("NFKD", self.subject).encode("ascii", "ignore").decode()
        slug = re.sub(r"[^a-z0-9]+", "-", plain.lower())[:60].strip("-") or "note"
        return f"{slug}-{self.id}.md"


def inert(line: str) -> str:
    """Return one line of someone else's text that Markdown and Obsidian show but never act on."""
    line = HIDDEN.sub("", line.replace("\t", " ")).strip()
    return ACTIVE.sub(lambda match: f"&#{ord(match[0])};", line)


def render(note: Note) -> str:
    title = " ".join(filter(None, map(inert, note.subject.splitlines())))
    quote = "\n".join(f"> {inert(line)}".rstrip() for line in note.body.splitlines())
    return f"---\nrelance_id: {note.id}\n---\n\n# {title}\n\n{quote}\n"


@contextmanager
def open_vault(root: Path) -> Iterator[int]:
    """Hold the vault for one writer. A second process fails instead of interleaving with it."""
    vault = os.open(root, DIRECTORY)
    try:
        fcntl.flock(vault, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield vault
    finally:
        os.close(vault)


def _files(vault: int, problems: list[OSError]) -> Iterator[tuple[int, str]]:
    """List every file with its open folder, never following a symlink out of the vault."""
    for _, _, names, folder in os.fwalk(".", onerror=problems.append, dir_fd=vault):
        for name in names:
            yield folder, name


def _unlink(folder: int, name: str) -> None:
    with suppress(FileNotFoundError):
        os.unlink(name, dir_fd=folder)
    os.fsync(folder)


def clear_partial(vault: int) -> None:
    """Remove files that a crash left half written."""
    for folder, name in _files(vault, []):
        if PARTIAL.fullmatch(name):
            _unlink(folder, name)


def write_note(vault: int, note: Note) -> None:
    """Put the note in place whole, then remove the file an earlier title gave it."""
    with suppress(FileExistsError):
        os.mkdir(note.folder, 0o700, dir_fd=vault)
        os.fsync(vault)
    folder = os.open(note.folder, DIRECTORY, dir_fd=vault)
    try:
        partial = f".{note.id}.tmp"
        _unlink(folder, partial)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        try:
            with os.fdopen(os.open(partial, flags, 0o600, dir_fd=folder), "wb") as output:
                output.write(render(note).encode())
                output.flush()
                os.fsync(output.fileno())
            os.replace(partial, note.filename, src_dir_fd=folder, dst_dir_fd=folder)
        except BaseException:
            _unlink(folder, partial)
            raise
        os.fsync(folder)
        # The caller holds up erasures meanwhile, so this looks no further than one folder.
        for name in os.listdir(folder):
            if name.endswith(f"-{note.id}.md") and name != note.filename:
                _unlink(folder, name)
    finally:
        os.close(folder)


def _marked(folder: int, name: str) -> set[str]:
    """The IDs on the marker lines of a file."""
    if not stat.S_ISREG(os.stat(name, dir_fd=folder, follow_symlinks=False).st_mode):
        return set()
    file = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
    with os.fdopen(file, "rb") as content:
        return {found.decode() for found in MARKER.findall(content.read(MARKER_BYTES))}


def _remove(vault: int, unwanted: Callable[[int, str], bool]) -> None:
    problems: list[OSError] = []
    for folder, name in _files(vault, problems):
        try:
            if unwanted(folder, name):
                os.unlink(name, dir_fd=folder)
                os.fsync(folder)
        except OSError as error:
            problems.append(error)
    # Anything unreadable may be a copy, and anything that vanished may have been renamed to a
    # place already searched. Report it, so that the whole search runs again.
    if problems:
        raise problems[0]


def remove_note(vault: int, note: UUID) -> None:
    """Remove every copy of a note, found by its ID in the name or, once renamed, in the text."""
    key = str(note)
    _remove(vault, lambda folder, name: key in name or key in _marked(folder, name))


def remove_unknown(vault: int, known: set[UUID]) -> None:
    """Remove every note that is not one of these, such as one written after a restored backup."""
    keys = set(map(str, known))

    def unknown(folder: int, name: str) -> bool:
        written = WRITTEN.fullmatch(name)
        return (written is not None and written[1] not in keys) or not _marked(folder, name) <= keys

    _remove(vault, unknown)


class VaultSink:
    def __init__(self, url: str, root: Path, *, writes: bool = True) -> None:
        self._url = url
        self._root = root
        self._writes = writes
        self._cleared = False

    def deliver(self, *, now: datetime, limit: int = BATCH) -> int:
        """Handle due deliveries, each in its own transaction. A failed one waits for its retry."""
        with open_vault(self._root) as vault, psycopg.connect(self._url, **LIMITS) as connection:
            if not self._cleared:
                clear_partial(vault)
                self._cleared = True
            for handled in range(limit):
                with connection.transaction():
                    if not self._deliver_next(connection, vault, now):
                        return handled
        return limit

    def _deliver_next(self, connection: psycopg.Connection[Any], vault: int, now: datetime) -> bool:
        with connection.cursor(row_factory=dict_row) as cursor:
            row = cursor.execute(
                "SELECT delivery, op, note, person, subject, body "
                "FROM knowledge.claim_vault_delivery(%s, %s)",
                (now, not self._writes),
            ).fetchone()
            if row is None:
                return False
            failure = None
            try:
                if row["op"] == "retract":
                    remove_note(vault, row["note"])
                elif row["op"] == "sweep":
                    known = cursor.execute("SELECT knowledge.vault_known_notes() AS note")
                    remove_unknown(vault, {entry["note"] for entry in known.fetchall()})
                else:
                    write_note(vault, Note(row["note"], row["person"], row["subject"], row["body"]))
            except Exception as error:
                # The message holds the file name, which comes from the note's title.
                failure = type(error).__name__
                log_event(
                    logger,
                    logging.WARNING,
                    "vault_delivery_failed",
                    delivery=row["delivery"],
                    error=type(error),
                )
            cursor.execute(
                "SELECT knowledge.finish_vault_delivery(%s, %s, %s)",
                (row["delivery"], now, failure),
            )
        return True

    def report(self) -> tuple[bool, dict[str, Any]]:
        with psycopg.connect(self._url, **LIMITS) as connection:
            row = connection.execute(
                "SELECT count(*), count(*) FILTER (WHERE attempts > 0) "
                "FROM knowledge.sink_deliveries WHERE sink = 'vault' AND status = 'pending'"
            ).fetchone()
        if row is None:
            raise RuntimeError("Could not count pending deliveries")
        return row[1] == 0, {"vault": {"pending": row[0], "retrying": row[1]}}

    def samples(self) -> list[Sample]:
        counts = self.report()[1]["vault"]
        return [Sample("vault_deliveries", counts[state], {"state": state}) for state in counts]


def from_env() -> FastAPI:
    sink = VaultSink(
        os.environ["DATABASE_URL"],
        Path(os.environ["RELANCE_VAULT_DIR"]),
        writes=enabled("RELANCE_KNOWLEDGE_ENABLED"),
    )

    async def deliver(now: datetime) -> int:
        return await asyncio.to_thread(sink.deliver, now=now, limit=BATCH)

    return job_app(Worker([Job("deliver_vault", 5, deliver)]), sink.report, measure=sink.samples)
