"""Exercise the vault's Markdown output and its files, without a database."""

import asyncio
import os
import stat
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock
from uuid import UUID, uuid4

import psycopg
import pytest
from fastapi.testclient import TestClient

from relance.knowledge import vault as module
from relance.knowledge.vault import (
    Note,
    VaultSink,
    clear_partial,
    open_vault,
    remove_note,
    remove_unknown,
)
from relance.worker import MAX_RETRY

NOW = datetime(2026, 2, 3, 10, tzinfo=UTC)


@pytest.fixture
def root(tmp_path: Path) -> Path:
    path = tmp_path / "vault"
    path.mkdir()
    return path


@pytest.fixture
def vault(root: Path) -> Iterator[int]:
    with open_vault(root) as descriptor:
        yield descriptor


def note(
    subject: str = "Synthetic title", *, person: bool = False, key: UUID | None = None
) -> Note:
    return Note(key or uuid4(), person, subject, "Fixture text")


def files(root: Path) -> list[str]:
    return sorted(str(path.relative_to(root)) for path in root.rglob("*") if not path.is_dir())


def test_each_note_is_one_private_file_named_by_slug_and_id(root: Path, vault: int) -> None:
    person, topic = note("Éloïse likes TEA!", person=True), note("日本")
    for entry in (person, topic, topic):
        module.write_note(vault, entry)
    assert files(root) == [f"people/eloise-likes-tea-{person.id}.md", f"topics/note-{topic.id}.md"]
    path = root / "people" / person.filename
    assert path.read_text() == (
        f"---\nrelance_id: {person.id}\n---\n\n# Éloïse likes TEA&#33;\n\n> Fixture text\n"
    )
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert len(note("word " * 40).filename) <= 60 + len(f"-{uuid4()}.md")


def test_a_new_title_replaces_the_earlier_file(root: Path, vault: int) -> None:
    first, other = note("First"), note("Other")
    second = note("Second", key=first.id)
    for entry in (first, other, second):
        module.write_note(vault, entry)
    assert files(root) == sorted([f"topics/{second.filename}", f"topics/{other.filename}"])


def test_removal_finds_renamed_moved_and_edited_copies(root: Path, vault: int) -> None:
    gone, kept = note("Gone"), note("Kept")
    module.write_note(vault, gone)
    module.write_note(vault, kept)
    original = root / "topics" / gone.filename
    text = original.read_text()
    moved = root / "archive" / "deep"
    moved.mkdir(parents=True)
    original.rename(moved / "My own title.md")
    (moved / "My own title.md").write_text("Owner line\n" + text + "\nOwner edit\n")
    (root / "crlf.md").write_bytes(text.replace("\n", "\r\n").encode())
    (root / "quoted.md").write_text(f'---\ntags: [a]\nrelance_id: "{gone.id}"\n---\n')
    (root / ".trash").mkdir()
    (root / ".trash" / f"Gone (copy) {gone.id}.md").write_text("Marker removed by the owner")
    (root / "topics" / f".{gone.id}.tmp").write_text("Left by a crash")
    # The owner's own page about the note is not a copy of it.
    link = root / "index.md"
    link.write_text(f"See [[{gone.filename}]] and relance_id: {gone.id}\n")
    remove_note(vault, gone.id)
    assert files(root) == ["index.md", f"topics/{kept.filename}"]
    remove_note(vault, gone.id)


def test_a_sweep_removes_only_notes_that_are_not_known(root: Path, vault: int) -> None:
    known, late, moved = note("Known"), note("Late", person=True), note("Moved")
    for entry in (known, late, moved):
        module.write_note(vault, entry)
    (root / "topics" / moved.filename).rename(root / "Renamed.md")
    (root / "topics" / known.filename).rename(root / "Mine.md")
    stripped = root / f"a-late-title-{uuid4()}.md"
    stripped.write_text("Marker removed by the owner")
    both = root / "both.md"
    both.write_text(f"relance_id: {known.id}\nrelance_id: {late.id}\n")
    owned = ["Page about a note.md", f"Export {uuid4()}.md", f"{uuid4()}.md", "image.png"]
    for name in owned:
        (root / name).write_text(f"See relance_id: {late.id}\n")
    remove_unknown(vault, {known.id})
    assert files(root) == sorted(["Mine.md", *owned])
    remove_unknown(vault, set())
    assert files(root) == sorted(owned)


@pytest.mark.parametrize("sweep", [False, True])
def test_removal_is_unfinished_while_anything_is_unreadable(
    root: Path, vault: int, monkeypatch: pytest.MonkeyPatch, sweep: bool
) -> None:
    gone = note()
    module.write_note(vault, gone)
    (root / "a-private.md").write_text("Another user's file")
    real = os.open

    def refuse(path: str, *args: int, **options: int) -> int:
        if path == "a-private.md":
            raise PermissionError
        return real(path, *args, **options)

    monkeypatch.setattr(os, "open", refuse)
    with pytest.raises(PermissionError):
        if sweep:
            remove_unknown(vault, set())
        else:
            remove_note(vault, gone.id)
    # The note itself is still removed at the first attempt.
    assert files(root) == ["a-private.md"]


def test_removal_is_unfinished_while_a_folder_cannot_be_listed(
    root: Path, vault: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    def walk(*_: object, onerror: object, **__: object) -> Iterator[object]:
        assert callable(onerror)
        onerror(PermissionError())
        yield from ()

    monkeypatch.setattr(os, "fwalk", walk)
    with pytest.raises(PermissionError):
        remove_note(vault, uuid4())


def test_a_copy_renamed_during_the_search_is_removed_by_the_next_one(
    root: Path, vault: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    gone = note()
    module.write_note(vault, gone)
    before, after = root / "before.md", root / "after.md"
    (root / "topics" / gone.filename).rename(before)
    real = os.stat

    def rename(path: object, *args: object, **options: object) -> os.stat_result:
        if path == before.name and before.exists():
            before.rename(after)
        return real(path, *args, **options)  # type: ignore[arg-type]

    with monkeypatch.context() as local:
        local.setattr(os, "stat", rename)
        with pytest.raises(FileNotFoundError):
            remove_note(vault, gone.id)
    assert files(root) == ["after.md"]
    remove_note(vault, gone.id)
    assert files(root) == []


def test_symlinks_never_lead_out_of_the_vault(root: Path, vault: int, tmp_path: Path) -> None:
    entry = note()
    outside = tmp_path / "outside"
    outside.mkdir()
    secret = outside / "secret.md"
    text = f"---\nrelance_id: {entry.id}\n---\n"
    secret.write_text(text)
    (outside / entry.filename).write_text(text)
    (root / "topics").symlink_to(outside)
    with pytest.raises(OSError):
        module.write_note(vault, entry)
    # Removal neither enters a linked folder nor follows a linked file.
    (root / "linked.md").symlink_to(secret)
    remove_note(vault, entry.id)
    assert (root / "linked.md").is_symlink()
    (root / "topics").unlink()
    # A link waiting under the note's own names is replaced, not written through.
    (root / "topics").mkdir()
    (root / "topics" / entry.filename).symlink_to(secret)
    (root / "topics" / f".{entry.id}.tmp").symlink_to(secret)
    module.write_note(vault, entry)
    assert not (root / "topics" / entry.filename).is_symlink()
    remove_note(vault, entry.id)
    assert files(root) == ["linked.md"]
    assert secret.read_text() == (outside / entry.filename).read_text() == text


def test_a_linked_vault_and_a_second_writer_are_refused(root: Path, vault: int) -> None:
    with pytest.raises(BlockingIOError), open_vault(root):
        pass
    alias = root.with_name("alias")
    alias.symlink_to(root)
    with pytest.raises(OSError), open_vault(alias):
        pass


def test_a_failed_write_keeps_the_old_file_and_leaves_no_partial_text(
    root: Path, vault: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = note()
    module.write_note(vault, entry)
    changed = Note(entry.id, False, entry.subject, "Changed text")
    with monkeypatch.context() as local:
        local.setattr(os, "replace", MagicMock(side_effect=OSError))
        with pytest.raises(OSError):
            module.write_note(vault, changed)
    assert files(root) == [f"topics/{entry.filename}"]
    assert "Fixture text" in (root / "topics" / entry.filename).read_text()
    (root / "topics" / f".{uuid4()}.tmp").write_text("Left by a crash")
    (root / "topics" / ".owner.tmp").write_text("Not ours")
    clear_partial(vault)
    assert files(root) == ["topics/.owner.tmp", f"topics/{entry.filename}"]


def connected(monkeypatch: pytest.MonkeyPatch, *rows: object) -> MagicMock:
    connect = MagicMock()
    monkeypatch.setattr("relance.knowledge.vault.psycopg.connect", connect)
    connection = connect.return_value.__enter__.return_value
    cursor = connection.cursor.return_value.__enter__.return_value
    cursor.execute.return_value.fetchone.side_effect = rows
    execute: MagicMock = cursor.execute
    return execute


def test_a_failed_delivery_records_only_the_error_class_and_the_rest_continue(
    root: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    good, gone = note("Good"), note("Private title")

    def row(number: int, op: str, entry: Note) -> dict[str, object]:
        return {
            "delivery": number,
            "op": op,
            "note": entry.id,
            "person": entry.person,
            "subject": entry.subject,
            "body": entry.body,
        }

    execute = connected(
        monkeypatch, row(1, "retract", gone), row(2, "upsert", gone), row(3, "upsert", good), None
    )
    real = module.write_note

    def write(vault: int, entry: Note) -> None:
        if entry.id == gone.id:
            raise OSError(28, "No space", entry.filename)
        real(vault, entry)

    monkeypatch.setattr(module, "write_note", write)
    assert VaultSink("unused", root).deliver(now=NOW) == 3
    finished = [call.args[1] for call in execute.call_args_list if "finish" in call.args[0]]
    assert finished == [(1, NOW, None), (2, NOW, "OSError"), (3, NOW, None)]
    assert "OSError" in caplog.text and "private-title" not in caplog.text
    assert files(root) == [f"topics/{good.filename}"]


def test_a_sweep_asks_which_notes_are_known(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    known, late = note("Known"), note("Late")
    with open_vault(root) as vault:
        module.write_note(vault, known)
        module.write_note(vault, late)
    execute = connected(monkeypatch, {"delivery": 1, "op": "sweep", "note": UUID(int=0)}, None)
    execute.return_value.fetchall.return_value = [{"note": known.id}]
    # A sweep removes, so it also runs while notes are not written.
    assert VaultSink("unused", root, writes=False).deliver(now=NOW) == 1
    assert files(root) == [f"topics/{known.filename}"]


def test_a_full_batch_is_reported_and_partials_are_cleared_once(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clear = MagicMock()
    monkeypatch.setattr(module, "clear_partial", clear)
    sink = VaultSink("unused", root, writes=False)
    entry = {"delivery": 1, "op": "retract", "note": uuid4()}
    execute = connected(monkeypatch, entry, entry, None)
    assert sink.deliver(now=NOW, limit=2) == 2
    assert execute.call_args_list[0].args[1] == (NOW, True)
    assert sink.deliver(now=NOW, limit=2) == 0
    clear.assert_called_once()


def test_the_service_delivers_and_reports_its_backlog(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DATABASE_URL", "unused")
    monkeypatch.setenv("RELANCE_VAULT_DIR", str(root))
    monkeypatch.setenv("RELANCE_KNOWLEDGE_ENABLED", "false")
    build = MagicMock(wraps=VaultSink)
    monkeypatch.setattr(module, "VaultSink", build)
    monkeypatch.setattr(VaultSink, "deliver", lambda *_, **__: 0)
    connect = MagicMock()
    monkeypatch.setattr("relance.knowledge.vault.psycopg.connect", connect)
    counted = connect.return_value.__enter__.return_value.execute.return_value.fetchone
    with TestClient(module.from_env()) as client:
        counted.return_value = (3, 0)
        body = client.get("/healthz").json()
        assert body["status"] == "ok" and body["vault"] == {"pending": 3, "retrying": 0}
        assert set(body["jobs"]) == {"deliver_vault"}
        counted.return_value = (3, 1)
        assert client.get("/healthz").json()["status"] == "degraded"
        counted.side_effect = psycopg.OperationalError
        assert client.get("/healthz").status_code == 503
        counted.side_effect = None
        counted.return_value = None
        with pytest.raises(RuntimeError, match="count pending"):
            client.get("/healthz")
    assert build.call_args.kwargs == {"writes": False}


def test_the_job_runs_the_sink_at_the_worker_clock(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DATABASE_URL", "unused")
    monkeypatch.setenv("RELANCE_VAULT_DIR", str(root))
    deliver = MagicMock(return_value=4)
    monkeypatch.setattr(VaultSink, "deliver", deliver)
    build = MagicMock()
    monkeypatch.setattr(module, "job_app", build)
    module.from_env()
    worker = build.call_args.args[0]
    [job] = worker._jobs
    assert asyncio.run(job.run(NOW)) == 4 and job.every < MAX_RETRY
    deliver.assert_called_once_with(now=NOW, limit=100)
