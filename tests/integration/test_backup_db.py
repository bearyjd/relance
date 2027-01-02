"""P5-04: a backup is encrypted, restores into an empty database, and fails without a trace."""

import io
import json
import os
import re
import secrets
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from typing import Any
from uuid import uuid4

import psycopg
import pyrage
import pytest
from psycopg import sql
from pyrage import x25519
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from test_purge_db import CANARY, OWNER, World, grant, seeded, text, world

from relance import deploy
from relance.db import backup
from relance.db.backup import BackupError
from relance.db.fields import FieldProtector
from relance.db.migrate import LOCK, upgrade

__all__ = ["seeded", "world"]  # fixtures
NOW = datetime(2026, 12, 23, 9, 30, tzinfo=UTC)
FIELD_KEY = secrets.token_bytes(32)


@dataclass
class Setup:
    world: World
    login: str  # the backup role on the source
    target: str  # an empty database
    folder: Path
    identity: x25519.Identity
    binding: dict[str, str]

    def back_up(self) -> Path:
        name, _ = backup.create(self.login, self.folder, str(self.identity.to_public()), NOW)
        return self.folder / name

    def restore(
        self, data: bytes, *, identity: Any = None, binding: dict[str, str] | None = None
    ) -> None:
        keys = [identity or self.identity]
        backup.restore(self.target, io.BytesIO(data), keys, binding or self.binding)

    def restored(self) -> World:
        urls = {
            role: make_url(url)
            .set(database=make_url(self.target).database)
            .render_as_string(hide_password=False)
            for role, url in self.world.urls.items()
        }
        # What the migrate service does on the next start, for the test's own role names.
        with psycopg.connect(self.target) as connection:
            grant(connection, {f"relance_{r}": str(make_url(u).username) for r, u in urls.items()})
        copy = World(self.target, urls, self.world.root, self.world.protector, self.world.sent)
        for key, value in vars(self.world).items():
            if key not in {"admin", "urls", "ingest", "sessions", "token", "client"}:
                setattr(copy, key, value)
        return copy

    def leftovers(self) -> int:
        with psycopg.connect(self.target) as connection:
            row = connection.execute(
                "SELECT (SELECT count(*) FROM pg_class WHERE relnamespace = 'public'::regnamespace)"
                " + (SELECT count(*) FROM pg_namespace WHERE nspname !~ '^pg_' "
                "AND nspname NOT IN ('information_schema', 'public'))"
            ).fetchone()
        assert row is not None
        return int(row[0])


@pytest.fixture
def setup(world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Setup]:
    suffix, password = uuid4().hex[:12], secrets.token_hex(16)
    login, target = f"backup_{suffix}", f"relance_restore_{suffix}"
    binding = {
        "mode": "simulator",
        "owner": str(OWNER),
        "field_key_sha256": sha256(FIELD_KEY).hexdigest(),
    }
    monkeypatch.setattr(deploy, "ROOT", tmp_path)
    monkeypatch.setenv("RELANCE_DEPLOY_MODE", "simulator")
    monkeypatch.setenv("RELANCE_SIGNAL_OWNER_ACI", str(OWNER))
    folder = tmp_path / "backups"
    for path in (folder, tmp_path / "field"):
        path.mkdir()
    deploy.secret("field").write_bytes(FIELD_KEY)
    bind(world.admin, binding)
    admin_url = os.environ["DATABASE_URL"]
    with psycopg.connect(admin_url, autocommit=True) as admin:
        admin.execute(
            sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                sql.Identifier(login), sql.Literal(password)
            )
        )
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(target)))
        try:
            with psycopg.connect(world.admin) as connection:
                grant(connection, {"relance_backup": login})
            yield Setup(
                world,
                make_url(world.admin)
                .set(username=login, password=password)
                .render_as_string(hide_password=False),
                make_url(admin_url).set(database=target).render_as_string(hide_password=False),
                folder,
                x25519.Identity.generate(),
                binding,
            )
        finally:
            admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(target)))
            with psycopg.connect(world.admin) as connection:
                connection.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(login)))
            admin.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(login)))


def bind(url: str, binding: dict[str, str]) -> None:
    """What deploy.provision leaves in every database."""
    with psycopg.connect(url) as connection:
        connection.execute(
            "INSERT INTO core.settings (key, value) VALUES ('compose_deployment', %s)",
            (json.dumps(binding),),
        )
        connection.execute(backup.IDENTIFY)
        connection.execute(
            "CREATE VIEW core.compose_deployment AS "
            "SELECT value FROM core.settings WHERE key = 'compose_deployment'"
        )


def contents(world: World) -> dict[str, list[str]]:
    return {table: sorted(map(text, rows)) for table, rows in world.tables().items()}


def test_a_restore_brings_back_every_row_and_body(setup: Setup) -> None:
    world = setup.world
    world.rows("INSERT INTO relay.commands (received_ts_ms, verb, outcome) VALUES (1, 'done', 'x')")
    world.sessions.record_failure(known_device=False)
    world.rows("INSERT INTO ingest.auto_enable DEFAULT VALUES")
    world.rows("INSERT INTO ingest.purged_chats VALUES (encode(sha256('fictional'), 'hex'))")
    before = contents(world)
    # Nothing is compared between empty tables, except those named here.
    empty = {"core.llm_calls", "core.purges", "core.extraction_pending"}
    assert {table for table, rows in before.items() if not rows} <= empty
    path = setup.back_up()

    data = path.read_bytes()
    assert data.startswith(b"age-encryption.org/v1\n")
    for secret in (CANARY.encode(), FIELD_KEY, FIELD_KEY.hex().encode(), b"ingest.messages"):
        assert secret not in data
    assert path.stat().st_mode & 0o777 == 0o600
    assert str(setup.identity) not in data.decode("latin-1")

    setup.restore(data)
    with psycopg.connect(setup.target) as connection:
        assert connection.execute("SELECT * FROM core.web_sessions").fetchall() == []
    copy = setup.restored()  # Signs in once.
    after = contents(copy)  # Opens every encrypted column with the field key.
    # The audit log is complete, and that sign-in came after its last entry.
    log = "SELECT id, action FROM core.audit_log ORDER BY id"
    *old_log, (last, action) = copy.rows(log)
    assert old_log == world.rows(log) and old_log[-1][1] == "login.failed"
    assert last > old_log[-1][0] and action == "login.succeeded"
    copy.rows("DELETE FROM core.audit_log WHERE id = %s", last)
    after["core.audit_log"] = contents(copy)["core.audit_log"]
    assert before.pop("core.web_sessions") and after.pop("core.web_sessions")
    assert before.pop("relay.drafts") and after.pop("relay.drafts") == []
    assert before.pop("relay.suggestions") and after.pop("relay.suggestions") == []
    # The deliberate changes: the copy is marked, takes in no conversation, and sweeps the vault.
    assert before.pop("core.settings") != after.pop("core.settings")
    # The switch for new chats goes off; what was purged is still remembered.
    assert before.pop("ingest.auto_enable") and after.pop("ingest.auto_enable") == []
    old, new = before.pop("ingest.conversations"), after.pop("ingest.conversations")
    assert len(old) == len(new) and any('"enabled": true' in row for row in old)
    assert all('"enabled": false' in row for row in new)
    name = "knowledge.sink_deliveries"
    (sweep,) = [row for row in after[name] if row not in before[name]]
    assert '"op": "sweep"' in sweep
    after[name].remove(sweep)
    assert after == before

    setting = "SELECT value FROM core.settings WHERE key = %s"
    assert copy.value(setting, "compose_deployment") == {**setup.binding, "isolated": True}
    # The same database for rotation. The next start does not rename it.
    copy.rows(backup.IDENTIFY)
    assert copy.value(setting, "database_id") == world.value(setting, "database_id")
    body = "SELECT id, body_enc, key_version FROM ingest.messages WHERE id = %s"
    key, blob, version = copy.rows(body, copy.shared)[0]
    assert copy.protector.reveal("message", key, blob, key_version=version) == (
        f"In the group {CANARY}"
    )
    # Numbers go on after the last one, and triggers work again.
    highest = copy.value("SELECT max(ref) FROM crm.items")
    assert copy.value("SELECT nextval(pg_get_serial_sequence('crm.items', 'ref'))") > highest
    assert copy.value("SHOW session_replication_role") == "origin"


def test_a_failed_restore_leaves_the_target_empty(setup: Setup) -> None:
    # Several of age's 64 KiB chunks, so that rows are already loaded when the damage shows.
    setup.world.rows(
        "INSERT INTO core.llm_calls (provider, model, purpose, status) "
        "SELECT 'fake', repeat('x', 1000), 'x', 'x' FROM generate_series(1, 300)"
    )
    data = setup.back_up().read_bytes()
    assert len(data) > 5 * 65536
    damaged = bytearray(data)
    damaged[-100] ^= 1
    wrong_key = {**setup.binding, "field_key_sha256": sha256(b"another").hexdigest()}
    for broken in (b"", data[:50], data[:4000], data[:-1], data[: len(data) // 2], bytes(damaged)):
        with pytest.raises(BackupError, match="cannot be opened"):
            setup.restore(broken)
        assert setup.leftovers() == 0
    with pytest.raises(BackupError, match="cannot be opened"):
        setup.restore(data, identity=x25519.Identity.generate())
    assert setup.leftovers() == 0
    for other in (wrong_key, {**setup.binding, "mode": "live"}):
        with pytest.raises(BackupError, match="field key, mode or owner"):
            setup.restore(data, binding=other)
        assert setup.leftovers() == 0
    # The same file and target work once nothing is wrong.
    setup.restore(data)
    assert setup.leftovers() > 0


def reencrypt(setup: Setup, pieces: bytes) -> bytes:
    """Anyone who knows the public key can write a file that decrypts."""
    return pyrage.encrypt(pieces, [setup.identity.to_public()])


def test_content_that_does_not_fit_the_schema_is_refused(setup: Setup) -> None:
    content = pyrage.decrypt(setup.back_up().read_bytes(), [setup.identity])
    size = int.from_bytes(content[:4], "big")
    header = json.loads(content[4 : 4 + size])
    rest = content[4 + size :]
    cases = [
        ({**header, "format": 2}, rest, "unknown format"),
        ({**header, "revision": "head"}, rest, "unknown format"),
        ({**header, "revision": "9999"}, rest, "newer version"),
        ({**header, "tables": header["tables"][1:]}, rest, "does not match the schema"),
        (header, rest + b"x", "unknown format"),
        (header, rest[:-10], "incomplete"),
        (header, b"\0\0\0\1x" + rest, "could not be stored"),
    ]
    for changed, tail, message in cases:
        with pytest.raises(BackupError, match=message) as caught:
            setup.restore(reencrypt(setup, backup.frame(json.dumps(changed).encode()) + tail))
        assert CANARY not in str(caught.value) and caught.value.__cause__ is None
        assert setup.leftovers() == 0


@pytest.mark.parametrize("statement", ["CREATE TABLE mine (id int)", "CREATE SCHEMA mine"])
def test_a_target_in_use_is_left_alone(setup: Setup, statement: str) -> None:
    data = setup.back_up().read_bytes()
    with psycopg.connect(setup.target) as connection:
        connection.execute(statement)
    with pytest.raises(BackupError, match="not empty"):
        setup.restore(data)
    assert setup.leftovers() == 1
    source = contents(setup.world)
    with pytest.raises(BackupError, match="not empty"):
        backup.restore(setup.world.admin, io.BytesIO(data), [setup.identity], setup.binding)
    assert contents(setup.world) == source


def test_a_restored_copy_stays_isolated_until_deletions_are_repeated(setup: Setup) -> None:
    world = setup.world
    data = setup.back_up().read_bytes()
    # Since the backup, the owner purged someone. The restore brings the person back.
    assert world.purge("contact", world.dana_contact) == 303
    setup.restore(data)
    copy = setup.restored()
    assert copy.left() != []
    bind_view(setup.target)

    for keyed in (True, False):  # ingest, then the relay, the vault and backups
        with pytest.raises(ValueError, match="has not been released"):
            deploy.check_binding(setup.target, keyed=keyed)
        deploy.check_binding(setup.target, keyed=keyed, isolated=True)  # web and worker

    assert copy.purge("contact", copy.dana_contact) == 303
    with pytest.raises(BackupError, match="still running"):
        backup.release(setup.target)
    copy.collect()  # The worker, without ingest.
    backup.release(setup.target)
    deploy.check_binding(setup.target)
    copy.finish()  # The vault confirms its part, which it could not do before.
    assert copy.left() == []
    # The first request came after the backup, so the restored log knows only the repeated one.
    asked = "SELECT object_id FROM core.audit_log WHERE action = 'contact.purge_requested'"
    assert copy.rows(asked) == [(copy.dana_contact,)]
    with pytest.raises(BackupError, match="not an isolated restore"):
        backup.release(setup.target)


def test_a_repeated_purge_reaches_notes_written_after_the_backup(setup: Setup) -> None:
    world = setup.world
    world.deliver()
    (kept,) = world.root.rglob(f"*{world.kept_note}*")
    kept = kept.rename(world.root / "Renamed by the owner.md")
    mine = world.root / "My own page.md"
    mine.write_text("Not a note")
    data = setup.back_up().read_bytes()
    late = f"Late {CANARY}"
    added = "SELECT knowledge.web_add_contact_note(%s, %s, %s, %s)"
    assert world.value(added, world.dana_contact, world.team, late, late) is True
    world.deliver()
    assert any(late in path.read_text() for path in world.root.rglob("late-*.md"))

    # The database is lost, and the vault volume is kept.
    setup.restore(data)
    copy = setup.restored()
    assert copy.purge("contact", copy.dana_contact) == 303
    copy.collect()
    backup.release(setup.target)
    # The worker does not report the purge as done before the vault has run.
    copy.collect()
    assert copy.value("SELECT count(*) FROM core.purges") == 1
    copy.finish()
    assert copy.left() == []
    assert kept.exists() and mine.exists()


def test_an_empty_database_never_rotates_away_the_backups_of_a_lost_one(setup: Setup) -> None:
    lost = setup.back_up()
    upgraded = create_engine(make_url(setup.target).set(drivername="postgresql+psycopg"))
    with upgraded.begin() as connection:
        upgrade(connection)
    upgraded.dispose()
    # Started before the restore: the field key's volume was still there, so the binding is equal.
    bind(setup.target, setup.binding)
    for days in (15, 30):
        name, removed = backup.create(
            setup.target,
            setup.folder,
            str(setup.identity.to_public()),
            NOW + timedelta(days=days),
        )
    assert removed == 1  # Its own first one.
    assert set(setup.folder.iterdir()) == {lost, setup.folder / name}


def bind_view(url: str) -> None:
    with psycopg.connect(url) as connection:
        connection.execute(
            "CREATE VIEW core.compose_deployment AS "
            "SELECT value FROM core.settings WHERE key = 'compose_deployment'"
        )


def test_the_backup_role_only_reads(setup: Setup) -> None:
    with psycopg.connect(setup.login, autocommit=True) as connection:
        for statement in (
            "SELECT * FROM core.web_sessions",
            "SELECT * FROM relay.drafts",
            "DELETE FROM ingest.messages",
            "UPDATE core.settings SET value = '{}'",
            "INSERT INTO ingest.events (type) VALUES ('x')",
            "SELECT nextval('ingest.events_seq_seq')",
            "SELECT core.advance_purge(1)",
            "CREATE TABLE ingest.mine (id int)",
        ):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                connection.execute(statement)


def test_a_backup_shows_one_moment(setup: Setup) -> None:
    world = setup.world
    with psycopg.connect(setup.login, autocommit=True) as connection:
        pieces = backup.dump(connection)
        content = next(pieces)
        world.rows("DELETE FROM ingest.reactions")
        content += b"".join(pieces)
    setup.restore(reencrypt(setup, content))
    assert world.value("SELECT count(*) FROM ingest.reactions") == 0
    assert setup.restored().value("SELECT count(*) FROM ingest.reactions") == 2


def test_a_backup_and_an_upgrade_wait_for_each_other(setup: Setup) -> None:
    with (
        psycopg.connect(setup.login, autocommit=True) as connection,
        psycopg.connect(setup.world.admin) as upgrading,
    ):
        attempt = "SELECT pg_try_advisory_xact_lock(%s, %s)"
        pieces = backup.dump(connection)
        next(pieces)
        assert upgrading.execute(attempt, LOCK).fetchone() == (False,)
        upgrading.rollback()
        pieces.close()
        connection.close()
        assert upgrading.execute(attempt, LOCK).fetchone() == (True,)


def test_a_backup_from_an_older_version_is_upgraded(setup: Setup) -> None:
    name = f"relance_old_{uuid4().hex[:12]}"
    url = make_url(setup.world.admin).set(database=name)
    with psycopg.connect(os.environ["DATABASE_URL"], autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        try:
            engine = create_engine(url.set(drivername="postgresql+psycopg"))
            with engine.begin() as connection:
                upgrade(connection, "0010")
            engine.dispose()
            old = url.render_as_string(hide_password=False)
            bind(old, setup.binding)
            with psycopg.connect(old) as source:
                source.execute(
                    "WITH scope AS (INSERT INTO ingest.conversations (channel, external_id, type, "
                    "title, enabled) VALUES ('signal', 'x', 'group', 'Old', true) RETURNING id) "
                    "INSERT INTO ingest.messages (conversation_id, channel, from_me, author_key, "
                    "sent_ts_ms, sent_at, kind, body_enc, writer_revision) "
                    "SELECT id, 'signal', true, 'me', 1, now(), 'text', 'x', 4 FROM scope"
                )
            made, _ = backup.create(old, setup.folder, str(setup.identity.to_public()), NOW)
        finally:
            admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))
    setup.restore((setup.folder / made).read_bytes())
    revision = "SELECT version_num FROM public.alembic_version"
    with psycopg.connect(setup.target) as target, psycopg.connect(setup.world.admin) as current:
        assert target.execute(revision).fetchone() == current.execute(revision).fetchone()
        assert target.execute(
            "SELECT title, enabled, sent_ts_ms FROM ingest.conversations c "
            "JOIN ingest.messages m ON m.conversation_id = c.id"
        ).fetchall() == [("Old", False, 1)]


def test_a_failed_backup_leaves_nothing_and_removes_nothing(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    kept = setup.back_up()
    old = setup.folder / re.sub(r"\d{8}T", "20200101T", kept.name, count=1)
    kept.rename(old)
    with psycopg.connect(setup.world.admin) as connection:
        login = sql.Identifier(str(make_url(setup.login).username))
        connection.execute(sql.SQL("REVOKE SELECT ON crm.items FROM {}").format(login))
    with pytest.raises(BackupError, match="no older one was removed"):
        setup.back_up()
    assert list(setup.folder.iterdir()) == [old]


def test_the_restored_bodies_need_the_field_key(setup: Setup) -> None:
    setup.restore(setup.back_up().read_bytes())
    copy = setup.restored()
    copy.protector = FieldProtector(secrets.token_bytes(32))
    with pytest.raises(AssertionError, match="encrypted column"):
        copy.tables()
