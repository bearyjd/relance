"""Deliver notes as the restricted vault role, through erasure, consent changes and crashes."""

import os
import secrets
import signal
import subprocess
import sys
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg import sql
from sqlalchemy.engine import make_url

from relance.db.backup import SWEEP
from relance.db.fields import FieldProtector
from relance.db.migrate import migrate
from relance.deploy import GRANTS
from relance.extraction.redactions import DerivedRedactions, SourceEvent
from relance.ingest.store import IngestStore
from relance.knowledge import vault as module
from relance.knowledge.vault import Note, VaultSink

OWNER = UUID("00000000-0000-4000-8000-000000000001")
START = 1760000000000


@dataclass
class Stack:
    admin: str
    vault: str
    root: Path
    store: IngestStore
    sender: str = field(default_factory=lambda: str(uuid4()))
    sent: int = START

    def scope(self, *, knowledge: bool = True) -> UUID:
        return self.store.enable(self.sender, "direct", "Synthetic scope", knowledge=knowledge)

    def deliver(self, *, after: float = 0, writes: bool = True) -> int:
        now = datetime.now(UTC) + timedelta(seconds=after)
        return VaultSink(self.vault, self.root, writes=writes).deliver(now=now)

    def files(self) -> list[str]:
        return sorted(
            str(path.relative_to(self.root)) for path in self.root.rglob("*") if path.is_file()
        )

    def rows(self, query: str, *values: object) -> list[tuple[Any, ...]]:
        with psycopg.connect(self.admin) as connection:
            return connection.execute(query, values).fetchall()

    def deliveries(self) -> list[tuple[Any, ...]]:
        return self.rows(
            "SELECT op, status, attempts, last_error FROM knowledge.sink_deliveries ORDER BY id"
        )

    def note(self, scope: UUID, subject: str = "Synthetic title", kind: str = "decision") -> UUID:
        """Store a message and approve a candidate that cites it, as the owner would."""
        self.sent += 1
        message = self.store.ingest(
            {
                "sourceUuid": self.sender,
                "dataMessage": {"timestamp": self.sent, "message": "Synthetic source"},
            }
        )
        assert message is not None
        with psycopg.connect(self.admin) as connection:
            row = connection.execute(
                "INSERT INTO knowledge.candidates (kind, conversation_id, subject, body, "
                "confidence) VALUES (%s, %s, %s, 'Fixture text', 0.9) RETURNING id, ref",
                (kind, scope, subject),
            ).fetchone()
            assert row is not None
            connection.execute(
                "INSERT INTO knowledge.candidate_dependencies (candidate_id, message_id, "
                "source_version_set) VALUES (%s, %s, true)",
                (row[0], message),
            )
            decided = connection.execute(
                "SELECT status, note_id FROM knowledge.decide_candidate("
                "%s, %s, 'approve', 1, NULL, NULL)",
                (scope, row[1]),
            ).fetchone()
        assert decided is not None and decided[0] == "approved"
        return UUID(str(decided[1]))

    def erase_last(self) -> None:
        self.store.ingest(
            {
                "sourceUuid": self.sender,
                "dataMessage": {
                    "timestamp": self.sent + 100000,
                    "remoteDelete": {"targetTimestamp": self.sent},
                },
            }
        )

    def collect(self) -> None:
        for kind, scope, message in self.rows(
            "SELECT type, conversation_id, message_id FROM ingest.events ORDER BY seq"
        ):
            DerivedRedactions(self.admin).apply(SourceEvent(kind, scope, message))


@pytest.fixture
def stack(tmp_path: Path) -> Iterator[Stack]:
    admin_url = os.environ["DATABASE_URL"]
    suffix = uuid4().hex
    name, role, password = f"relance_vault_{suffix}", f"vault_{suffix}", secrets.token_hex(16)
    with psycopg.connect(admin_url, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        admin.execute(
            sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                sql.Identifier(role), sql.Literal(password)
            )
        )
        url = make_url(admin_url).set(database=name)
        database = url.render_as_string(hide_password=False)
        try:
            migrate(database)
            with psycopg.connect(database) as connection:
                connection.execute(
                    "CREATE VIEW core.compose_deployment AS SELECT '{}'::jsonb AS value"
                )
                for grant in GRANTS:
                    if "relance_vault" in grant:
                        connection.execute(grant.replace("relance_vault", role))
            root = tmp_path / "vault"
            root.mkdir()
            restricted = url.set(username=role, password=password)
            yield Stack(
                database,
                restricted.render_as_string(hide_password=False),
                root,
                IngestStore(database, FieldProtector(secrets.token_bytes(32)), OWNER),
            )
        finally:
            admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))
            admin.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(role)))


def test_an_approved_note_is_written_once_and_removed_after_a_remote_delete(stack: Stack) -> None:
    scope = stack.scope()
    kept = stack.note(scope, "Kept")
    gone = stack.note(scope, "../../Gone", "person_fact")
    assert (stack.deliver(), stack.deliver()) == (2, 0)
    assert stack.files() == [f"people/gone-{gone}.md", f"topics/kept-{kept}.md"]
    assert stack.deliveries() == [("upsert", "done", 1, None)] * 2
    # The owner renames, moves and edits the file before the sender deletes the message.
    renamed = stack.root / "topics" / "My title.md"
    (stack.root / "people" / f"gone-{gone}.md").rename(renamed)
    renamed.write_text(renamed.read_text() + "\nOwner's own line\n")
    stack.erase_last()
    stack.collect()
    assert stack.deliver() == 1
    assert stack.files() == [f"topics/kept-{kept}.md"]
    assert stack.deliveries()[-1] == ("retract", "done", 1, None)


def test_an_erased_source_stops_the_write_before_redaction_catches_up(stack: Stack) -> None:
    stack.note(stack.scope())
    stack.erase_last()
    assert stack.deliver() == 0
    assert stack.deliveries() == [("upsert", "pending", 0, None)]
    stack.collect()
    assert stack.deliver() == 1
    assert stack.files() == [] and stack.deliveries() == [("retract", "done", 1, None)]


def test_a_source_removed_by_retention_keeps_its_note_but_a_missing_one_does_not(
    stack: Stack,
) -> None:
    note = stack.note(stack.scope())
    with psycopg.connect(stack.admin) as connection:
        with connection.transaction(force_rollback=True):
            connection.execute("DELETE FROM ingest.messages")
            assert connection.execute(
                "SELECT knowledge.vault_note_allowed(%s)", (note,)
            ).fetchone() == (False,)
        connection.execute(
            "UPDATE ingest.messages SET body_enc = NULL, erased_at = now(), "
            "erased_reason = 'retention'"
        )
    assert stack.deliver() == 1 and len(stack.files()) == 1


def test_consent_is_checked_at_delivery_and_a_held_note_waits_for_it(stack: Stack) -> None:
    scope = stack.scope()
    candidate = stack.note(scope, "Candidate")
    with psycopg.connect(stack.admin) as connection:
        contact = connection.execute(
            "SELECT contact_id FROM ingest.identities WHERE value = %s", (stack.sender,)
        ).fetchone()
        assert contact is not None
        assert connection.execute(
            "SELECT knowledge.web_add_contact_note(%s, %s, 'Manual', 'Fixture')",
            (contact[0], scope),
        ).fetchone() == (True,)
        manual = connection.execute(
            "SELECT id FROM knowledge.notes WHERE origin = 'web'"
        ).fetchone()
        assert manual is not None
        connection.execute("UPDATE ingest.conversations SET enabled = false")
    assert stack.deliver() == 0 and stack.files() == []
    # A note from the owner's own chat belongs to no conversation, so none can withhold it.
    with psycopg.connect(stack.admin) as connection:
        connection.execute("SELECT knowledge.relay_add_note('Own', 'Fixture')")
    assert stack.deliver() == 1
    [own] = (stack.root / "topics").iterdir()
    own.unlink()
    # A manual note needs an enabled conversation, a candidate's note also needs knowledge.
    stack.scope(knowledge=False)
    assert stack.deliver() == 1
    assert stack.files() == [f"people/manual-{manual[0]}.md"]
    assert stack.deliveries()[0] == ("upsert", "pending", 0, None)
    stack.scope()
    assert stack.deliver() == 1
    assert f"topics/candidate-{candidate}.md" in stack.files()


def test_an_erasure_waits_for_the_write_in_progress(
    stack: Stack, monkeypatch: pytest.MonkeyPatch
) -> None:
    scope = stack.scope()
    stack.note(scope)
    real, checked = module.write_note, []

    def write(vault: int, note: Note) -> None:
        real(vault, note)
        for change in ("FOR UPDATE", "FOR NO KEY UPDATE"):
            with (
                psycopg.connect(stack.admin) as other,
                pytest.raises(psycopg.errors.LockNotAvailable),
            ):
                other.execute(
                    f"SELECT 1 FROM ingest.conversations WHERE id = %s {change} NOWAIT",  # noqa: S608
                    (scope,),
                )
            checked.append(change)

    monkeypatch.setattr(module, "write_note", write)
    assert stack.deliver() == 1 and len(checked) == 2
    stack.erase_last()
    stack.collect()
    assert stack.deliver() == 1 and stack.files() == []


def test_a_consent_change_committed_while_the_claim_waits_is_seen(stack: Stack) -> None:
    stack.note(stack.scope())
    with (
        psycopg.connect(stack.admin) as owner,
        psycopg.connect(stack.vault, autocommit=True) as sink,
        psycopg.connect(stack.admin, autocommit=True) as watcher,
        ThreadPoolExecutor(max_workers=1) as pool,
    ):
        owner.execute("UPDATE ingest.conversations SET knowledge_enabled = false")
        # The claim picks the note before the change commits, then waits for the locked row.
        claim = pool.submit(
            lambda: sink.execute(
                "SELECT * FROM knowledge.claim_vault_delivery(now(), false)"
            ).fetchall()
        )
        deadline = time.monotonic() + 4
        while watcher.execute(
            "SELECT wait_event_type FROM pg_stat_activity WHERE pid = %s", (sink.info.backend_pid,)
        ).fetchone() != ("Lock",):
            assert time.monotonic() < deadline and not claim.done()
            time.sleep(0.01)
        owner.commit()
        assert claim.result() == []


KILLED = """
import os, signal, sys
from datetime import UTC, datetime
from pathlib import Path
from relance.knowledge.vault import VaultSink

real = getattr(os, sys.argv[3])
def die(*args, **options):
    if sys.argv[4] == "after":
        real(*args, **options)
    os.kill(os.getpid(), signal.SIGKILL)
sink = VaultSink(sys.argv[1], Path(sys.argv[2]))
if sys.argv[3] == "unlink":
    sink._cleared = True
setattr(os, sys.argv[3], die)
sink.deliver(now=datetime.now(UTC))
"""


def kill_at(stack: Stack, call: str, moment: str) -> None:
    command = [sys.executable, "-c", KILLED, stack.vault, str(stack.root), call, moment]
    root = Path(__file__).parents[2]
    assert subprocess.run(command, cwd=root).returncode == -signal.SIGKILL


@pytest.mark.parametrize("moment", ["before", "after"])
def test_a_process_killed_around_the_rename_converges_on_restart(stack: Stack, moment: str) -> None:
    note = stack.note(stack.scope(), "Title")
    kill_at(stack, "replace", moment)
    left = f"topics/.{note}.tmp" if moment == "before" else f"topics/title-{note}.md"
    assert stack.files() == [left]
    assert stack.deliveries() == [("upsert", "pending", 0, None)]
    assert (stack.deliver(), stack.deliver()) == (1, 0)
    assert stack.files() == [f"topics/title-{note}.md"]
    assert "Fixture text" in (stack.root / stack.files()[0]).read_text()


@pytest.mark.parametrize("moment", ["before", "after"])
def test_text_left_by_a_killed_write_is_removed_if_its_source_is_erased(
    stack: Stack, moment: str
) -> None:
    stack.note(stack.scope())
    kill_at(stack, "replace", moment)
    assert len(stack.files()) == 1
    stack.erase_last()
    stack.collect()
    assert stack.deliver() == 1 and stack.files() == []
    assert stack.deliveries() == [("retract", "done", 1, None)]


def test_a_partial_file_is_cleared_on_restart_even_without_consent(stack: Stack) -> None:
    stack.note(stack.scope())
    kill_at(stack, "replace", "before")
    stack.scope(knowledge=False)
    assert stack.deliver() == 0 and stack.files() == []


@pytest.mark.parametrize("moment", ["before", "after"])
def test_a_process_killed_around_a_removal_finishes_it_on_restart(
    stack: Stack, moment: str
) -> None:
    stack.note(stack.scope())
    stack.deliver()
    stack.erase_last()
    stack.collect()
    kill_at(stack, "unlink", moment)
    assert stack.deliveries()[-1] == ("retract", "pending", 0, None)
    assert stack.deliver() == 1 and stack.files() == []
    assert stack.deliveries()[-1] == ("retract", "done", 1, None)


def test_failures_back_off_to_a_cap_without_blocking_other_deliveries(stack: Stack) -> None:
    scope = stack.scope()
    stack.note(scope, "Topic")
    person = stack.note(scope, "Person", "person_fact")
    # A linked folder makes every write to topics fail.
    (stack.root / "topics").symlink_to(stack.root.parent)
    assert stack.deliver() == 2
    assert stack.files() == [f"people/person-{person}.md"]
    assert stack.deliveries()[0] == ("upsert", "pending", 1, "NotADirectoryError")
    assert stack.deliver(after=4) == 0
    assert stack.deliver(after=6) == 1
    assert stack.deliveries()[0][2] == 2
    with psycopg.connect(stack.admin) as connection:
        for attempts, wait in ((0, 5), (1, 10), (9, 2560), (10, 3600), (500, 3600)):
            connection.execute(
                "UPDATE knowledge.sink_deliveries SET attempts = %s WHERE status = 'pending'",
                (attempts,),
            )
            assert connection.execute(
                "SELECT knowledge.finish_vault_delivery(id, '2026-02-03Z', 'OSError') "
                "FROM knowledge.sink_deliveries WHERE status = 'pending'"
            ).fetchall()
            assert connection.execute(
                "SELECT retry_at - '2026-02-03Z' FROM knowledge.sink_deliveries "
                "WHERE status = 'pending'"
            ).fetchone() == (timedelta(seconds=wait),)
        connection.rollback()
    (stack.root / "topics").unlink()
    assert stack.deliver(after=30) == 1
    assert stack.deliveries()[0] == ("upsert", "done", 3, None)
    assert VaultSink(stack.vault, stack.root).report() == (
        True,
        {"vault": {"pending": 0, "retrying": 0}},
    )


def test_removals_continue_when_knowledge_is_off_and_are_never_undone(stack: Stack) -> None:
    scope = stack.scope()
    gone = stack.note(scope, "Gone")
    stack.deliver()
    stack.note(scope, "Waiting")
    with psycopg.connect(stack.admin) as connection:
        # A removal wins over a write of the same note, whatever order they were queued in.
        connection.execute(
            "INSERT INTO knowledge.sink_deliveries (note_id, sink, op) "
            "VALUES (%s, 'vault', 'retract'), (%s, 'vault', 'upsert'), (%s, 'webhook', 'upsert')",
            (gone, gone, gone),
        )
    assert stack.deliver(writes=False) == 1 and stack.files() == []
    assert stack.deliver() == 1
    assert [name.split("-")[0] for name in stack.files()] == ["topics/waiting"]


def test_a_stalled_write_cannot_hold_an_erasure_for_long(stack: Stack) -> None:
    stack.note(stack.scope())
    with psycopg.connect(stack.vault) as connection:
        assert connection.execute(
            "SELECT op FROM knowledge.claim_vault_delivery(now(), false)"
        ).fetchall() == [("upsert",)]
        assert connection.execute("SHOW idle_in_transaction_session_timeout").fetchone() == ("5s",)
        connection.rollback()
        connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        with pytest.raises(psycopg.errors.InvalidParameterValue, match="read committed"):
            connection.execute("SELECT * FROM knowledge.claim_vault_delivery(now(), false)")


def test_a_sweep_keeps_the_files_of_live_notes_only(
    stack: Stack, monkeypatch: pytest.MonkeyPatch
) -> None:
    scope = stack.scope()
    live, erased = stack.note(scope, "Live"), stack.note(scope, "Erased")
    assert stack.deliver() == 2
    stack.erase_last()
    stack.collect()
    # Files whose rows are gone or erased, as after a restore. Consent turned off changes nothing.
    stack.rows("UPDATE knowledge.sink_deliveries SET status = 'done' RETURNING 1")
    (stack.root / "Renamed.md").write_text(f"relance_id: {uuid4()}\n")
    stack.rows("UPDATE ingest.conversations SET enabled = false RETURNING 1")
    with psycopg.connect(stack.admin) as connection:
        connection.execute(SWEEP)
    with monkeypatch.context() as local:
        local.setattr(module, "remove_unknown", MagicMock(side_effect=PermissionError))
        assert stack.deliver(writes=False) == 1
    assert stack.deliveries()[-1] == ("sweep", "pending", 1, "PermissionError")
    assert stack.deliver(after=6, writes=False) == 1
    assert stack.deliveries()[-1] == ("sweep", "done", 2, None)
    assert stack.files() == [f"topics/live-{live}.md"]
    assert erased != live


@pytest.mark.parametrize(
    "statement",
    [
        "SELECT subject FROM knowledge.notes",
        "SELECT body FROM knowledge.candidates",
        "SELECT note_id FROM knowledge.sink_deliveries",
        "UPDATE knowledge.sink_deliveries SET status = 'done'",
        "INSERT INTO knowledge.sink_deliveries (sink) VALUES ('vault')",
        "SELECT knowledge.vault_note_allowed(gen_random_uuid())",
        "SELECT id FROM knowledge.notes",
        "SELECT * FROM knowledge.decide_candidate(NULL, 1, 'approve', 1, NULL, NULL)",
        "SELECT 1 FROM ingest.conversations",
        "SELECT 1 FROM ingest.messages",
        "SELECT 1 FROM crm.items",
        "SELECT 1 FROM core.settings",
    ],
)
def test_the_vault_role_reads_notes_only_through_a_claim(stack: Stack, statement: str) -> None:
    with (
        psycopg.connect(stack.vault) as connection,
        pytest.raises(psycopg.errors.InsufficientPrivilege),
    ):
        connection.execute(statement)
