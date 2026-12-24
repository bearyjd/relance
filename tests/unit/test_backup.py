"""Backup files, their rotation and the recovery commands, without a database."""

import io
import json
import os
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from unittest.mock import MagicMock, Mock

import psycopg
import pyrage
import pytest
from pyrage import x25519

from relance import deploy
from relance.db import backup
from relance.db.backup import BackupError

NOW = datetime(2026, 12, 23, 9, 30, tzinfo=UTC)
TAG = "0123abcd"
TABLES = [["core", "one", ["a", "b"]], ["core", "two", ["c"]]]


def add(
    folder: Path, days: float, *, data: bytes = b"x", tag: str = TAG, intact: bool = True
) -> Path:
    taken = (NOW - timedelta(days=days)).strftime(backup.STAMP)
    digest = sha256(data if intact else data + b"?").hexdigest()[:16]
    path = folder / f"relance-{taken}-{tag}-{digest}.age"
    path.write_bytes(data)
    return path


def test_rotation_removes_only_expired_backups(tmp_path: Path) -> None:
    new, recent, edge = add(tmp_path, 0), add(tmp_path, 13.9), add(tmp_path, 14)
    for days in (14.1, 15, 400):
        add(tmp_path, days)
    assert backup.rotate(tmp_path, TAG, NOW) == 3
    assert set(tmp_path.iterdir()) == {new, recent, edge}
    assert backup.rotate(tmp_path, TAG, NOW) == 0


def test_rotation_never_touches_other_files(tmp_path: Path) -> None:
    add(tmp_path, 0)
    expired = add(tmp_path, 30)
    outside = tmp_path.parent / f"{tmp_path.name}-outside"
    outside.write_bytes(b"x")
    names = [
        "notes.txt",
        f"{expired.name}.txt",
        f"copy-{expired.name}",
        f"{expired.name}\n",
        expired.name.replace(".age", ".AGE"),
        expired.name.replace("relance-", "relance-9"),
        f"relance-20201340T000000Z-{TAG}-{'0' * 16}.age",
        "relance-20200101T000000Z.age",
    ]
    kept = {tmp_path / name for name in names}
    for path in kept:
        path.write_bytes(b"x")
    # Another database's backup, a link and a directory, all with expired names.
    kept.add(add(tmp_path, 31, tag="ffffffff"))
    link, folder = add(tmp_path, 32), add(tmp_path, 33)
    link.unlink()
    link.symlink_to(outside)
    folder.unlink()
    folder.mkdir()
    before = set(tmp_path.iterdir())
    assert backup.rotate(tmp_path, TAG, NOW) == 1
    assert set(tmp_path.iterdir()) == before - {expired}
    assert outside.read_bytes() == b"x"


def test_rotation_keeps_the_newest_intact_backup(tmp_path: Path) -> None:
    older, good = add(tmp_path, 40), add(tmp_path, 30)
    broken = add(tmp_path, 20, intact=False)
    newest = add(tmp_path, 0, data=b"", intact=False)
    assert backup.rotate(tmp_path, TAG, NOW) == 1
    assert not older.exists()
    assert set(tmp_path.iterdir()) == {good, broken, newest}
    # With no intact one left, nothing says which of them could still help.
    good.unlink()
    assert backup.rotate(tmp_path, TAG, NOW) == 0
    # One that is intact is enough, however old the others are.
    add(tmp_path, 1)
    assert backup.rotate(tmp_path, TAG, NOW) == 1
    assert not broken.exists() and newest.exists()


def test_rotation_removes_what_a_killed_run_left(tmp_path: Path) -> None:
    for days in (0, 15):
        taken = (NOW - timedelta(days=days)).strftime(backup.STAMP)
        (tmp_path / f"relance-{taken}-{TAG}.partial").touch()
    assert backup.rotate(tmp_path, TAG, NOW) == 1
    assert [path.name for path in tmp_path.iterdir()] == [f"relance-20261223T093000Z-{TAG}.partial"]


# ---------------------------------------------------------------- making one


def fake_database(
    monkeypatch: pytest.MonkeyPatch, pieces: list[bytes], *, named: bool = True
) -> Mock:
    connect = MagicMock()
    connection = connect.return_value.__enter__.return_value
    connection.execute.return_value.fetchone.return_value = (
        (f"{TAG}-0000-4000-8000-000000000000",) if named else None
    )
    monkeypatch.setattr(psycopg, "connect", connect)
    monkeypatch.setattr(backup, "dump", lambda _: (piece for piece in pieces))
    return connect


def test_a_backup_is_encrypted_to_the_owner_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = x25519.Identity.generate()
    pieces = [b"canary", b"y" * 200_000, b"end"]
    fake_database(monkeypatch, pieces)
    expired = add(tmp_path, 15)
    name, removed = backup.create("unused", tmp_path, f"{key.to_public()}\n", NOW)
    assert removed == 1 and not expired.exists()
    assert [path.name for path in tmp_path.iterdir()] == [name]
    match = backup.NAME.fullmatch(name)
    assert match and match.groups()[:2] == ("20261223T093000Z", TAG)
    data = (tmp_path / name).read_bytes()
    assert match[3] == sha256(data).hexdigest()[:16]
    assert b"canary" not in data
    assert pyrage.decrypt(data, [key]) == b"".join(pieces)
    with pytest.raises(pyrage.DecryptError):
        pyrage.decrypt(data, [x25519.Identity.generate()])


def test_a_backup_that_fails_leaves_the_others(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = str(x25519.Identity.generate().to_public())
    expired = add(tmp_path, 15)

    def interrupted(_: object) -> Iterator[bytes]:
        yield b"x" * 100_000
        raise psycopg.OperationalError("canary")

    connect = fake_database(monkeypatch, [])
    monkeypatch.setattr(backup, "dump", interrupted)
    with pytest.raises(BackupError, match="no older one was removed") as caught:
        backup.create("unused", tmp_path, key, NOW)
    assert "canary" not in str(caught.value)
    connect.side_effect = psycopg.OperationalError("canary")
    with pytest.raises(BackupError, match="no older one was removed"):
        backup.create("unused", tmp_path, key, NOW)
    assert list(tmp_path.iterdir()) == [expired]


def test_a_backup_needs_a_public_key_and_a_named_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    identity = x25519.Identity.generate()
    connect = fake_database(monkeypatch, [], named=False)
    for wrong in ("", "age1", str(identity)):
        with pytest.raises(BackupError, match="public key") as caught:
            backup.create("unused", tmp_path, wrong, NOW)
        assert str(identity) not in str(caught.value)
    connect.assert_not_called()
    with pytest.raises(BackupError, match="no ID yet"):
        backup.create("unused", tmp_path, str(identity.to_public()), NOW)
    assert list(tmp_path.iterdir()) == []


# ---------------------------------------------------------------- the content


def content(**changes: object) -> bytes:
    header = {"format": 1, "revision": "0028", "tables": TABLES, **changes}
    pieces = [json.dumps(header).encode(), b"1\t2\n", b"3\t4\n", b"", b""]
    return b"".join(map(backup.frame, [*pieces, json.dumps([["core", "s", 7, True]]).encode()]))


def fake_target(monkeypatch: pytest.MonkeyPatch) -> tuple[MagicMock, MagicMock]:
    monkeypatch.setattr(backup, "upgrade", Mock())
    monkeypatch.setattr(backup, "layout", lambda _: [tuple(table) for table in TABLES])
    monkeypatch.setattr(backup, "sequences", lambda _: [("core", "s")])
    target = MagicMock()
    copy = target.connection.driver_connection.cursor.return_value.copy.return_value
    return target, copy.__enter__.return_value.write


@pytest.mark.parametrize("size", [1, 3, 8192])
def test_content_loads_in_pieces_of_any_size(monkeypatch: pytest.MonkeyPatch, size: int) -> None:
    target, write = fake_target(monkeypatch)
    sink, data = backup.Loader(target), content()
    for start in range(0, len(data), size):
        assert not sink.finished
        sink.write(data[start : start + size])
    assert sink.finished
    assert [call.args[0] for call in write.call_args_list] == [b"1\t2\n", b"3\t4\n"]
    with pytest.raises(BackupError, match="unknown format"):
        sink.write(b"more")


@pytest.mark.parametrize(
    "changes,message",
    [
        ({"format": 2}, "unknown format"),
        ({"revision": "head"}, "unknown format"),
        ({"tables": TABLES[:1]}, "does not match the schema"),
    ],
)
def test_other_content_is_refused_before_any_row(
    monkeypatch: pytest.MonkeyPatch, changes: dict[str, object], message: str
) -> None:
    target, write = fake_target(monkeypatch)
    sink = backup.Loader(target)
    with pytest.raises(BackupError, match=message):
        sink.write(content(**changes))
    first = sink.error
    with pytest.raises(BackupError, match=message):
        sink.write(b"the rest")
    assert sink.error is first
    write.assert_not_called()


def test_an_identity_file_may_hold_comments() -> None:
    key = x25519.Identity.generate()
    (found,) = backup.identities(f"# created: today\n# public key: x\n\n{key}\n")
    assert str(found) == str(key)
    for wrong in ("", "# nothing\n", "AGE-SECRET-KEY-1", str(key.to_public())):
        with pytest.raises(BackupError, match="standard input"):
            backup.identities(wrong)


# ---------------------------------------------------------------- the commands


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(deploy, "ROOT", tmp_path)
    monkeypatch.setenv("RELANCE_SIGNAL_OWNER_ACI", deploy.SIMULATOR_OWNER)
    monkeypatch.setenv("RELANCE_DEPLOY_MODE", "")  # Put back after the test.
    monkeypatch.delenv("RELANCE_DEPLOY_MODE")
    monkeypatch.setenv("POSTGRES_PASSWORD", "synthetic")
    monkeypatch.setattr(os, "fchown", lambda *_: None)
    for name in ("backups", "backup-db", "field"):
        (tmp_path / name).mkdir()
    deploy.secret("backup-db").write_text("synthetic credential")
    return tmp_path


def standard_input(monkeypatch: pytest.MonkeyPatch, data: bytes) -> None:
    monkeypatch.setattr("sys.stdin", io.TextIOWrapper(io.BytesIO(data)))


def test_the_backup_command_uses_its_own_role(
    root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    check, create = Mock(), Mock(return_value=("name.age", 2))
    monkeypatch.setattr(deploy, "check_binding", check)
    monkeypatch.setattr(backup, "create", create)
    monkeypatch.setenv("RELANCE_BACKUP_RECIPIENT", "age1synthetic")
    deploy.main("backup")
    url = "postgresql://relance_backup:synthetic%20credential@postgres/relance"
    # Without `isolated`, so a restored copy with resurrected messages is not backed up again.
    check.assert_called_once_with(url, keyed=False)
    assert create.call_args.args[:3] == (url, root / "backups", "age1synthetic")
    assert capsys.readouterr().out == "Backup complete: name.age. Expired backups removed: 2\n"
    check.side_effect = ValueError("This restored database has not been released")
    with pytest.raises(SystemExit, match="has not been released"):
        deploy.main("backup")
    assert create.call_count == 1


@pytest.mark.parametrize(
    "owner,mode",
    [(deploy.SIMULATOR_OWNER, "simulator"), ("00000000-0000-4000-8000-000000000002", "live")],
)
def test_the_restore_command_reads_the_identity_from_standard_input(
    root: Path, monkeypatch: pytest.MonkeyPatch, owner: str, mode: str
) -> None:
    restore = Mock()
    monkeypatch.setattr(backup, "restore", restore)
    monkeypatch.setenv("RELANCE_SIGNAL_OWNER_ACI", owner)
    key = x25519.Identity.generate()
    (root / "backups/one.age").write_bytes(b"x")
    for field_key, error in ((None, "Restore the matching field key"), (b"x", "32 bytes")):
        if field_key:
            deploy.secret("field").write_bytes(field_key)
        standard_input(monkeypatch, str(key).encode())
        monkeypatch.setenv("POSTGRES_PASSWORD", "synthetic")
        with pytest.raises(SystemExit, match=error):
            deploy.main("restore", "one.age")
    deploy.secret("field").write_bytes(bytes(32))
    monkeypatch.setenv("POSTGRES_PASSWORD", "synthetic")
    standard_input(monkeypatch, str(key).encode())
    deploy.main("restore", "/host/path/one.age")
    url, file, (used,), binding = restore.call_args.args
    assert url == "postgresql://relance:synthetic@postgres/relance"
    assert file.name == str(root / "backups/one.age") and str(used) == str(key)
    assert binding == {
        "mode": mode,
        "owner": owner,
        "field_key_sha256": sha256(bytes(32)).hexdigest(),
    }
    standard_input(monkeypatch, str(key).encode())
    monkeypatch.setenv("POSTGRES_PASSWORD", "synthetic")
    with pytest.raises(SystemExit, match="could not be read"):
        deploy.main("restore", "missing.age")


def test_the_field_key_is_installed_once(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for wrong in (b"", b"k" * 31, b"k" * 33):
        standard_input(monkeypatch, wrong)
        with pytest.raises(SystemExit, match="32-byte"):
            deploy.main("field-key")
    standard_input(monkeypatch, b"\xff" * 32)
    deploy.main("field-key")
    standard_input(monkeypatch, b"k" * 32)
    with pytest.raises(SystemExit, match="empty volume"):
        deploy.main("field-key")
    assert deploy.secret("field").read_bytes() == b"\xff" * 32


def test_releasing_must_be_spelled_out(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    release = Mock()
    monkeypatch.setattr(backup, "release", release)
    for arguments in ((), ("--yes",)):
        with pytest.raises(SystemExit, match="Usage"):
            deploy.main("release", *arguments)
    with pytest.raises(SystemExit, match="Usage"):
        deploy.main("restore")
    release.assert_not_called()
    deploy.main("release", "--deletions-reapplied")
    release.assert_called_once()


def test_a_release_needs_an_isolated_copy_without_purges(monkeypatch: pytest.MonkeyPatch) -> None:
    connect = MagicMock()
    monkeypatch.setattr(psycopg, "connect", connect)
    execute = connect.return_value.__enter__.return_value.execute
    for answers, message in (
        ([None], "not an isolated"),
        ([(False,)], "not an isolated"),
        ([(True,), (True,)], "still running"),
    ):
        execute.return_value.fetchone.side_effect = answers
        with pytest.raises(BackupError, match=message):
            backup.release("unused")
        assert not any("UPDATE core" in str(call) for call in execute.call_args_list)
    execute.return_value.fetchone.side_effect = [(True,), (False,)]
    backup.release("unused")
    assert "UPDATE core.settings" in str(execute.call_args)
    connect.side_effect = psycopg.OperationalError("canary")
    with pytest.raises(BackupError, match="Nothing was released"):
        backup.release("unused")
