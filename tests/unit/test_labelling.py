"""The labelled set stays inside data/eval/ and only holds what the owner may still see."""

import asyncio
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock
from uuid import UUID, uuid4

import pytest
from psycopg import sql

from relance.db.fields import FieldProtector
from relance.web.label_file import LabelFile, LabelFileError, Line
from relance.web.labelling import (
    FIELDS,
    MAX_SEGMENT,
    InvalidLabel,
    Labelling,
    LabelUnavailable,
    SegmentChanged,
    View,
    build_record,
)

ROOT = Path(__file__).resolve().parents[2]
START = datetime(2026, 3, 2, 9, 0, tzinfo=UTC)


def view(*, knowledge: bool = True, kind: str = "direct") -> View:
    texts = [
        ("p1", "Can you send the fixture list by tomorrow"),
        ("me", "I'll send it tonight"),
        ("p1", "We decided to use the blue folder"),
    ]
    messages = [
        {
            "id": uuid4(),
            "sent_at": START + timedelta(minutes=index),
            "mid": f"m{index + 1}",
            "from": author,
            "ts": (START + timedelta(minutes=index)).isoformat(),
            "text": text,
        }
        for index, (author, text) in enumerate(texts)
    ]
    conversation = {"id": uuid4(), "title": "Fixture", "type": kind}
    return View(
        {**conversation, "knowledge_enabled": knowledge},
        messages,
        ["p1", "me"],
        UUID(str(messages[0]["id"])),
        UUID(str(messages[-1]["id"])),
    )


def form(**values: str) -> dict[str, str]:
    return {name: "" for name in FIELDS} | values


def labels(digest: str = "") -> dict[str, str]:
    return form(
        digest=digest,
        item_0_kind="ask",
        item_0_who="p1",
        item_0_src="m1",
        item_0_due="2026-03-03",
        item_1_kind="commitment",
        item_1_who="p1",
        item_1_src="m2",
        note_0_kind="decision",
        note_0_src="m3",
        open_0_kind="waiting_on_them",
        open_0_who="p1",
        open_0_summary="Could you send the fixture list",
        open_0_outcome="done",
        open_0_src="m3",
        tags="deadline",
    )


def test_labelled_file_runs_through_the_eval_script(tmp_path: Path) -> None:
    record = build_record(view(), labels())
    with LabelFile(tmp_path).locked() as directory:
        directory.write([Line.of(record)])
    corpus = tmp_path / "data" / "eval" / "labelled.jsonl"
    report = tmp_path / "report.json"
    result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "eval.py"),
            "--baseline",
            str(ROOT / "eval" / "baseline.json"),
            "--corpus",
            str(corpus),
            "--report",
            str(report),
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    # 2 means the corpus was refused; 1 only reports that the synthetic floors are not met.
    assert result.returncode in (0, 1), result.stderr
    summary = json.loads(report.read_text())
    assert summary["segments"] == 1
    assert summary["metrics"]["corpus"]["item_labels"]["ask"] == 1
    assert summary["metrics"]["corpus"]["knowledge_labels"] == 1
    assert summary["metrics"]["corpus"]["resolution_labels"] == 1
    assert summary["metrics"]["corpus"]["due_date_labels"] == 1
    assert corpus.stat().st_mode & 0o777 == 0o600


def test_record_carries_aliases_and_every_label() -> None:
    shown = view(kind="group")
    record = build_record(shown, labels())
    assert record["expected"] == {
        "items": [
            {"kind": "ask", "who": "p1", "sources": ["m1"], "due": "2026-03-03"},
            {"kind": "commitment", "who": "p1", "sources": ["m2"]},
        ],
        "knowledge": [{"kind": "decision", "sources": ["m3"]}],
        "resolutions": [{"ref": 1, "outcome": "done", "sources": ["m3"]}],
    }
    assert record["tags"] == ["deadline", "group"]
    assert record["now"] == shown.messages[-1]["ts"]
    assert "Fixture" not in json.dumps(record["messages"])
    assert all("id" not in row and "sent_at" not in row for row in shown.wire())


@pytest.mark.parametrize(
    "change",
    [
        {"item_0_src": "m9"},
        {"item_0_src": "m1 m1"},
        {"item_0_src": ""},
        {"item_0_kind": "reminder"},
        {"item_0_who": "me"},
        {"item_0_due": "20260303"},
        {"item_0_due": "soon"},
        {"item_0_kind": ""},
        {"item_2_due": "2026-03-03"},
        {"note_0_kind": "rumour"},
        {"note_0_kind": ""},
        {"open_0_summary": " "},
        {"open_0_summary": "x" * 161},
        {"open_0_outcome": "maybe"},
        {"open_0_outcome": ""},
        {"open_0_src": ""},
        {"open_0_kind": ""},
        {"tags": "Not-A-Tag"},
        {"tags": " ".join("abcdefghijk")},
    ],
)
def test_incomplete_or_uncited_labels_are_refused(change: dict[str, str]) -> None:
    with pytest.raises(InvalidLabel):
        build_record(view(), labels() | change)


def test_knowledge_labels_need_knowledge_consent() -> None:
    with pytest.raises(InvalidLabel):
        build_record(view(knowledge=False), labels())
    record = build_record(view(knowledge=False), labels() | {"note_0_kind": "", "note_0_src": ""})
    assert record["conversation"] == {"type": "direct", "knowledge": False}


@pytest.mark.parametrize("linked", ["data", "data/eval"])
def test_a_symlinked_directory_is_never_followed(tmp_path: Path, linked: str) -> None:
    root, outside = tmp_path / "checkout", tmp_path / "outside"
    (outside / "eval").mkdir(parents=True)
    root.mkdir()
    link = root / linked
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(outside, target_is_directory=True)
    with pytest.raises(LabelFileError) as refused, LabelFile(root).locked() as directory:
        directory.write([Line.of({"id": "seg"})])
    assert str(tmp_path) not in str(refused.value)
    assert sorted(path.name for path in outside.rglob("*")) == ["eval"]


def overlay_mount() -> tuple[str, str]:
    """The overlay's writable bind mount: the host path and where the container sees it."""
    text = (ROOT / "compose.labelling.yaml").read_text()
    ((source, target),) = re.findall(r"^\s*- (\./[^:\s]+):([^:\s]+):Z$", text, re.MULTILINE)
    return source, target


@pytest.mark.parametrize("relative", [False, True])
def test_a_linked_eval_directory_is_refused_behind_the_overlay_mount(
    tmp_path: Path, relative: bool
) -> None:
    checkout, outside, container = (tmp_path / name for name in ("checkout", "outside", "app"))
    outside.mkdir()
    (checkout / "data").mkdir(parents=True)
    (checkout / "data" / "eval").symlink_to(
        Path("../../outside") if relative else outside, target_is_directory=True
    )
    source, target = overlay_mount()
    assert target.startswith("/app/")
    mounted = container / target.removeprefix("/app/")
    mounted.parent.mkdir(parents=True)
    # Compose resolves a link in the bind source itself, and nothing inside what it mounts.
    shutil.copytree((checkout / source).resolve(), mounted, symlinks=True)

    with pytest.raises(LabelFileError), LabelFile(container).locked() as directory:
        directory.write([Line.of({"id": "seg"})])
    assert list(outside.iterdir()) == []


ANCHOR = "/run/relance/labelling-anchor"
CHECKOUT = "/home/fixture/relance"
MARKER = f"{CHECKOUT}/compose.labelling.yaml"


def mount_table(tmp_path: Path, data: str | None, anchor: str | None, device: str = "8:1") -> Path:
    """A mountinfo file as the web container sees it, with these two sources."""
    lines = ["600 500 0:99 / / ro,relatime - overlay overlay ro"]
    if data:
        lines.append(f"601 600 {device} {data} {tmp_path}/data rw,relatime - ext4 /dev/sda1 rw")
    if anchor:
        lines.append(f"602 600 8:1 {anchor} {ANCHOR} ro,relatime master:1 - ext4 /dev/sda1 rw")
    table = tmp_path / "mountinfo"
    table.write_text("\n".join(lines) + "\n")
    return table


@pytest.mark.parametrize("replaced", ["", "//deleted"])
def test_the_checkouts_own_data_directory_is_used_behind_the_overlay(
    tmp_path: Path, replaced: str
) -> None:
    table = mount_table(tmp_path, f"{CHECKOUT}/data", MARKER + replaced)
    with LabelFile(tmp_path, Path(ANCHOR), table).locked() as directory:
        directory.write([Line.of({"id": "seg"})])
    assert (tmp_path / "data" / "eval" / "labelled.jsonl").exists()


@pytest.mark.parametrize(
    ("data", "anchor", "device"),
    [
        pytest.param("/home/fixture/synced", MARKER, "8:1", id="linked"),
        pytest.param("/home/fixture/synced/data", MARKER, "8:1", id="linked-to-another-data"),
        pytest.param(CHECKOUT, MARKER, "8:1", id="linked-to-the-checkout"),
        pytest.param(f"{CHECKOUT}/data", MARKER, "8:2", id="other-filesystem"),
        pytest.param(
            f"{CHECKOUT}/data", "/home/fixture/dotfiles/x.yaml", "8:1", id="linked-anchor"
        ),
        pytest.param(None, MARKER, "8:1", id="data-not-mounted"),
        pytest.param(f"{CHECKOUT}/data", None, "8:1", id="anchor-not-mounted"),
    ],
)
def test_a_data_mount_from_elsewhere_is_left_untouched(
    tmp_path: Path, data: str | None, anchor: str | None, device: str
) -> None:
    # What the link points at already holds a set and the leftover of a killed write.
    mounted = tmp_path / "data"
    (mounted / "eval").mkdir(parents=True)
    for name in ("labelled.jsonl", ".labelled.jsonl.leftover"):
        (mounted / "eval" / name).write_text("kept")
    before = sorted(mounted.rglob("*"))
    table = mount_table(tmp_path, data, anchor, device)

    with pytest.raises(LabelFileError), LabelFile(tmp_path, Path(ANCHOR), table).locked():
        pytest.fail("the directory was opened")

    assert sorted(mounted.rglob("*")) == before


def test_a_refused_mount_is_not_given_an_eval_directory(tmp_path: Path) -> None:
    (tmp_path / "data").mkdir()
    table = mount_table(tmp_path, "/home/fixture/synced", MARKER)
    with pytest.raises(LabelFileError), LabelFile(tmp_path, Path(ANCHOR), table).locked():
        pytest.fail("the directory was opened")
    assert list((tmp_path / "data").iterdir()) == []


def test_an_unreadable_mount_table_refuses_the_directory(tmp_path: Path) -> None:
    store = LabelFile(tmp_path, Path(ANCHOR), tmp_path / "absent")
    with pytest.raises(LabelFileError) as refused, store.locked():
        pytest.fail("the directory was opened")
    assert str(tmp_path) not in str(refused.value)
    assert not (tmp_path / "data").exists()


def test_the_overlay_mounts_its_own_file_as_the_anchor_it_names() -> None:
    text = (ROOT / "compose.labelling.yaml").read_text()
    assert f"RELANCE_LABELLING_ANCHOR: {ANCHOR}\n" in text
    # Beside data, and not relabelled: the app compares the two sources.
    assert f"- ./compose.labelling.yaml:{ANCHOR}:ro\n" in text
    assert overlay_mount() == ("./data", "/app/data")


def test_the_overlay_needs_a_file_that_only_the_documented_steps_make() -> None:
    """podman-compose reads env_file first, and only then creates a missing mount source."""
    text = (ROOT / "compose.labelling.yaml").read_text()
    assert "    env_file: ./data/labelling.env\n" in text


def labelling_commands() -> str:
    """The shell block in HUMAN_STEPS.md that turns the labelling page on."""
    text = (ROOT / "docs" / "HUMAN_STEPS.md").read_text()
    blocks = re.findall(r"^```sh\n(.*?)^```$", text, re.MULTILINE | re.DOTALL)
    (block,) = [block for block in blocks if "compose.labelling.yaml up" in block]
    return str(block)


@pytest.mark.parametrize("linked", [None, "data", "data/eval"])
def test_the_documented_steps_stop_at_a_linked_directory(
    tmp_path: Path, linked: str | None
) -> None:
    checkout, outside = tmp_path / "checkout", tmp_path / "outside"
    outside.mkdir()
    checkout.mkdir()
    if linked:
        link = checkout / linked
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(outside, target_is_directory=True)
    # Stand-ins that only record the call: no container engine is touched.
    stubs = 'podman() { echo "podman $*" >>calls; }\nrelance() { echo "relance $*" >>calls; }\n'
    result = subprocess.run(
        ["bash", "-c", stubs + labelling_commands()],
        cwd=checkout,
        capture_output=True,
        text=True,
        check=True,
    )

    calls = checkout / "calls"
    if linked:
        assert not calls.exists() and "not links" in result.stderr
        assert list(outside.iterdir()) == []
    else:
        assert calls.read_text().splitlines() == [
            "podman unshare chown -R 10001:10001 data/eval",
            "relance -f compose.labelling.yaml up -d",
        ]
        assert (checkout / "data" / "eval").is_dir()
        assert (checkout / "data" / "labelling.env").read_bytes() == b""
        assert (checkout / "data").stat().st_mode & 0o005 == 0o005


def test_the_upgrade_steps_send_labelling_users_back_to_the_whole_block() -> None:
    """The overlay mounts data, which an older setup left closed to the container user."""
    text = (ROOT / "docs" / "HUMAN_STEPS.md").read_text()
    upgrade = text.split("\n## Upgrade\n")[1].split("\n## ")[0]
    assert "run the whole block in [step 7](#7-label-your-evaluation-set) again" in upgrade
    assert "chmod o+rx data" in labelling_commands()


def test_no_documented_command_repeats_the_base_file_after_the_live_overlay() -> None:
    """A second compose.yaml puts the services back in simulator mode."""
    text = (ROOT / "docs" / "HUMAN_STEPS.md").read_text()
    shorthand = re.search(r"^relance\(\) \{ (.*) \}$", text, re.MULTILINE)
    assert shorthand and "-f compose.yaml -f compose.signal.yaml" in shorthand[1]
    # Named once, in the shorthand: any other `-f compose.yaml` would be added on top of it.
    assert len(re.findall(r"-f\s+compose\.yaml", text)) == 1
    assert "relance -f compose.bridge.yaml up -d" in text


@pytest.mark.parametrize("hard", [False, True])
def test_a_link_in_place_of_the_file_never_changes_its_target(tmp_path: Path, hard: bool) -> None:
    outside = tmp_path / "outside.jsonl"
    outside.write_text('{"id": "keep"}\n')
    target = tmp_path / "data" / "eval" / "labelled.jsonl"
    target.parent.mkdir(parents=True)
    if hard:
        os.link(outside, target)
    else:
        target.symlink_to(outside)
        with pytest.raises(LabelFileError), LabelFile(tmp_path).locked() as directory:
            directory.read()
    with LabelFile(tmp_path).locked() as directory:
        directory.write([Line.of({"id": "new"})])
    assert outside.read_text() == '{"id": "keep"}\n'
    assert not target.is_symlink() and json.loads(target.read_text()) == {"id": "new"}


def test_unsafe_or_unreadable_files_are_refused_and_kept(tmp_path: Path) -> None:
    store = Labelling("unused", FieldProtector(secrets.token_bytes(32)), LabelFile(tmp_path))
    folder = tmp_path / "data" / "eval"
    folder.mkdir(parents=True)
    target = folder / "labelled.jsonl"
    for content in (b"not json\n", b"[1]\n", b'{"a": 1, "a": 2}\n'):
        target.write_bytes(content)
        with pytest.raises(LabelFileError):
            store.refresh(MagicMock())
        assert target.read_bytes() == content
    target.unlink()
    os.mkfifo(target)
    with pytest.raises(LabelFileError), LabelFile(tmp_path).locked() as directory:
        directory.read()


def test_interrupted_writes_leave_no_copy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    folder = tmp_path / "data" / "eval"
    folder.mkdir(parents=True)
    (folder / ".labelled.jsonl.killed").write_text("left by a killed write")

    def fail(*_args: object, **_kwargs: object) -> None:
        raise OSError("disk full")

    with LabelFile(tmp_path).locked() as directory:
        assert list(folder.iterdir()) == []
        monkeypatch.setattr(os, "rename", fail)
        with pytest.raises(OSError):
            directory.write([Line.of({"id": "seg"})])
    assert list(folder.iterdir()) == []


def test_labelled_path_is_ignored_by_git() -> None:
    result = subprocess.run(
        ["git", "check-ignore", "-q", "data/eval/labelled.jsonl"], cwd=ROOT, check=False
    )
    assert result.returncode == 0


class Database:
    """Answers the labelling queries from a fictional message list."""

    def __init__(self, protector: FieldProtector) -> None:
        self.protector = protector
        self.conversation: dict[str, object] | None = {
            "id": uuid4(),
            "title": "Fixture",
            "type": "group",
            "knowledge_enabled": True,
        }
        self.rows: list[dict[str, object]] = []

    def add(self, author: str, text: str, **extra: object) -> UUID:
        identity, index = uuid4(), len(self.rows)
        self.rows.append(
            {
                "id": identity,
                "from_me": author == "me",
                "author_key": author,
                "sent_ts_ms": index,
                "sent_at": START + timedelta(minutes=index),
                "body_enc": self.protector.protect("message", identity, text),
                "key_version": 1,
                "quote_author_key": None,
                "quote_ts_ms": None,
                "mentions_me": False,
            }
            | extra
        )
        return identity

    def execute(self, statement: str | sql.Composed, params: tuple[object, ...]) -> MagicMock:
        query = statement if isinstance(statement, str) else statement.as_string()
        cursor = MagicMock()
        if "ingest.conversations" in query:
            assert "AND enabled FOR SHARE" in query
            cursor.fetchone.return_value = self.conversation
            return cursor
        assert "body_enc IS NOT NULL AND erased_at IS NULL" in query
        readable = [dict(row) for row in self.rows if row["body_enc"] is not None]
        if "WHERE id = ANY" in query or "AND id = ANY" in query:
            wanted = params[-1]
            assert isinstance(wanted, list)
            cursor.fetchall.return_value = [row for row in readable if row["id"] in wanted]
        elif "DESC LIMIT" in query:
            cursor.fetchall.return_value = readable[::-1]
        else:
            first, last, limit = params[1], params[3], params[5]
            assert isinstance(first, int) and isinstance(last, int) and isinstance(limit, int)
            cursor.fetchall.return_value = [
                row for row in readable if first <= int(str(row["sent_ts_ms"])) <= last
            ][:limit]
        return cursor


def test_segments_are_offered_saved_and_dropped_with_their_sources(tmp_path: Path) -> None:
    protector = FieldProtector(secrets.token_bytes(32))
    database = Database(protector)
    first = database.add("alpha", "Can you bring the fixture kit")
    database.add("beta", "")
    second = database.add("me", "Sure", quote_author_key="alpha", quote_ts_ms=0)
    last = database.add("beta", "Thanks", mentions_me=True)
    erased = database.add("alpha", "Removed", body_enc=None)
    store = Labelling("unused", protector, LabelFile(tmp_path))
    tx = MagicMock()
    tx.execute.side_effect = database.execute
    assert database.conversation is not None
    scope = database.conversation["id"]
    assert isinstance(scope, UUID)

    _, offered = store.recent(tx, scope)
    assert [row["id"] for row in offered] == [first, second, last]
    with pytest.raises(LabelUnavailable):
        store.view(tx, scope, first, erased)
    with pytest.raises(InvalidLabel):
        store.view(tx, scope, last, first)
    shown = store.view(tx, scope, first, last)
    assert shown.participants == ["p1", "p2", "me"]
    assert [(row["mid"], row["from"]) for row in shown.wire()] == [
        ("m1", "p1"),
        ("m2", "me"),
        ("m3", "p2"),
    ]
    assert shown.wire()[1]["quote"] == "m1" and shown.wire()[2]["mentions_me"] is True

    with pytest.raises(SegmentChanged):
        store.save(tx, scope, first, last, form(digest="stale"))
    assert store.refresh(tx) == 0
    store.save(tx, scope, first, last, form(digest=shown.digest))
    store.save(tx, scope, first, last, form(digest=shown.digest, tags="noise"))
    store.save(tx, scope, second, last, form(digest=store.view(tx, scope, second, last).digest))
    target = tmp_path / "data" / "eval" / "labelled.jsonl"
    assert [json.loads(line)["tags"] for line in target.read_text().splitlines()] == [
        ["noise", "group"],
        ["group"],
    ]

    database.rows[0]["body_enc"] = None  # remote delete or retention
    assert store.refresh(tx) == 1
    assert "fixture kit" not in target.read_text()
    database.rows[3]["body_enc"] = protector.protect("message", last, "Edited")
    assert store.refresh(tx) == 0
    assert target.read_text() == ""

    database.conversation = None
    for refused in (
        lambda: store.recent(tx, scope),
        lambda: store.view(tx, scope, second, last),
        lambda: store.save(tx, scope, second, last, form(digest=shown.digest)),
    ):
        with pytest.raises(LabelUnavailable):
            refused()


def test_oversized_segments_and_untraceable_copies(tmp_path: Path) -> None:
    protector = FieldProtector(secrets.token_bytes(32))
    database = Database(protector)
    ids = [database.add("alpha", f"Fixture {index}") for index in range(MAX_SEGMENT + 1)]
    store = Labelling("unused", protector, LabelFile(tmp_path))
    tx = MagicMock()
    tx.execute.side_effect = database.execute
    with pytest.raises(InvalidLabel):
        store.view(tx, uuid4(), ids[0], ids[-1])
    handwritten: dict[str, object] = {"id": "by-hand"}
    broken: dict[str, object] = {
        "id": "broken",
        "source": {"m1": "not-a-uuid"},
        "messages": [{"mid": "m1"}],
    }
    with LabelFile(tmp_path).locked() as directory:
        directory.write([Line.of(handwritten), Line.of(broken)])
    assert store.refresh(tx) == 1
    with LabelFile(tmp_path).locked() as directory:
        assert [line.record for line in directory.read()] == [handwritten]


@pytest.mark.parametrize("damage", [b"oops", b"[1]", b'{"a": 1, "a": 2}', b"\xff"])
def test_damage_never_stops_stale_copies_being_dropped(tmp_path: Path, damage: bytes) -> None:
    protector = FieldProtector(secrets.token_bytes(32))
    database = Database(protector)
    deleted = database.add("alpha", "Deleted fixture sentence")
    unreadable = database.add("alpha", "Unreadable fixture sentence")
    kept = database.add("alpha", "Kept fixture sentence")
    store = Labelling("unused", protector, LabelFile(tmp_path))
    tx = MagicMock()
    tx.execute.side_effect = database.execute
    assert database.conversation is not None
    scope = database.conversation["id"]
    assert isinstance(scope, UUID)
    for identity in (deleted, unreadable, kept):
        shown = store.view(tx, scope, identity, identity)
        store.save(tx, scope, identity, identity, form(digest=shown.digest))
    target = tmp_path / "data" / "eval" / "labelled.jsonl"
    survivor = target.read_bytes().splitlines()[2]
    by_hand = b'{ "id": "by-hand",  "note": "caf\xc3\xa9" }'
    target.write_bytes(target.read_bytes() + damage + b"\n" + by_hand + b"\n")

    database.rows[0]["body_enc"] = None
    database.rows[1]["body_enc"] = b"x" * 40  # cannot be authenticated
    with pytest.raises(LabelFileError):
        store.refresh(tx)
    # Only whole lines are removed: the rest stay byte for byte, including the damaged one.
    assert target.read_bytes().splitlines() == [survivor, damage, by_hand]
    shown = store.view(tx, scope, kept, kept)
    with pytest.raises(LabelFileError):
        store.save(tx, scope, kept, kept, form(digest=shown.digest, tags="noise"))
    assert target.read_bytes().splitlines() == [survivor, damage, by_hand]


def test_the_size_limit_stops_saves_but_never_removals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    protector = FieldProtector(secrets.token_bytes(32))
    database = Database(protector)
    first = database.add("alpha", "First fixture sentence")
    second = database.add("alpha", "Second fixture sentence")
    store = Labelling("unused", protector, LabelFile(tmp_path))
    tx = MagicMock()
    tx.execute.side_effect = database.execute
    assert database.conversation is not None
    scope = database.conversation["id"]
    assert isinstance(scope, UUID)
    for identity in (first, second):
        shown = store.view(tx, scope, identity, identity)
        store.save(tx, scope, identity, identity, form(digest=shown.digest))
    target = tmp_path / "data" / "eval" / "labelled.jsonl"
    before = target.read_bytes()

    monkeypatch.setattr("relance.web.labelling.MAX_BYTES", 10)
    with pytest.raises(LabelFileError):
        store.save(tx, scope, second, second, form(digest=shown.digest, tags="noise"))
    assert target.read_bytes() == before
    database.rows[0]["body_enc"] = None
    assert store.refresh(tx) == 1
    assert b"First fixture" not in target.read_bytes()


@pytest.mark.parametrize("setting", [None, "false", "1", "true"])
def test_only_the_literal_setting_turns_labelling_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, setting: str | None
) -> None:
    from fastapi.testclient import TestClient

    from relance.web import browser

    key, secret = tmp_path / "field.key", tmp_path / "secret"
    key.write_bytes(secrets.token_bytes(32))
    key.chmod(0o600)
    secret.write_text("fixture")
    for name, value in {
        "DATABASE_URL": "unused",
        "RELANCE_FIELD_KEY_FILE": str(key),
        "RELANCE_SIGNAL_OWNER_ACI": str(uuid4()),
        "RELANCE_WEB_PASSWORD_FILE": str(secret),
        "RELANCE_GATEWAY_ORIGIN": "http://gateway.invalid",
        "RELANCE_GATEWAY_DISCOVERY_TOKEN_FILE": str(secret),
        "RELANCE_WEB_HOSTS": "testserver",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("RELANCE_LABELLING_ANCHOR", raising=False)
    if setting is None:
        monkeypatch.delenv("RELANCE_LABELLING", raising=False)
    else:
        monkeypatch.setenv("RELANCE_LABELLING", setting)
    sessions, ingest, labelling = MagicMock(), MagicMock(), MagicMock()
    sessions.return_value.active.return_value = True
    sessions.return_value.csrf.return_value = "fixture-csrf"
    sessions.return_value.authorized_read.return_value = 0
    ingest.return_value.configured_conversations.return_value = []
    monkeypatch.setattr(browser, "Sessions", sessions)
    monkeypatch.setattr(browser, "IngestStore", ingest)
    monkeypatch.setattr(browser, "GatewayDiscovery", MagicMock())
    monkeypatch.setattr(browser, "Labelling", labelling)

    client = TestClient(browser.from_env(), base_url="https://testserver")

    assert client.get("/label").status_code == (200 if setting == "true" else 404)
    if setting == "true":
        assert labelling.call_args.args[2]._root == ROOT
        # On the host there is no mount to compare: the app opens data without following links.
        assert labelling.call_args.args[2]._anchor is None
        monkeypatch.setenv("RELANCE_LABELLING_ANCHOR", ANCHOR)
        browser.from_env()
        assert labelling.call_args.args[2]._anchor == Path(ANCHOR)
    else:
        labelling.assert_not_called()


def test_web_reconciles_in_the_background(monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi.testclient import TestClient

    from relance.web import browser

    ran = MagicMock()
    labelling = MagicMock(spec=Labelling)
    labelling.reconcile.side_effect = [RuntimeError("private detail"), None, None]

    async def pause(_seconds: float) -> None:
        ran()
        if ran.call_count >= 2:
            await asyncio.Event().wait()

    monkeypatch.setattr(asyncio, "sleep", pause)
    app = browser.create_app(
        MagicMock(), MagicMock(), MagicMock(), ["testserver"], labelling=labelling
    )
    with TestClient(app):
        for _ in range(200):
            if ran.call_count >= 2:
                break
            time.sleep(0.01)
    assert labelling.reconcile.call_count == 2


@pytest.mark.parametrize("enabled", [False, True])
def test_label_routes_are_off_by_default_and_owner_only(enabled: bool) -> None:
    from fastapi.testclient import TestClient

    from relance.web import browser
    from relance.web.auth import Sessions

    labelling = MagicMock(spec=Labelling) if enabled else None
    sessions = MagicMock(spec=Sessions)
    sessions.csrf.return_value = "fixture-csrf"
    sessions.authorized_read.side_effect = lambda _token, operation: operation(MagicMock())
    store = MagicMock()
    scope = uuid4()
    store.configured_conversations.return_value = [
        {"id": scope, "title": "Fixture <chat>", "type": "direct", "enabled": True},
        {"id": uuid4(), "title": "Withheld", "type": "direct", "enabled": False},
    ]
    app = browser.create_app(store, sessions, MagicMock(), ["testserver"], labelling=labelling)
    client = TestClient(app, base_url="https://testserver", follow_redirects=False)
    shown = view()
    segment = f"/label/{scope}/segment?start={shown.start}&end={shown.end}"
    paths = ("/label", f"/label/{scope}", segment)

    sessions.active.return_value = False
    for path in paths:
        assert client.get(path).headers["location"] == "/login"
    assert client.post(segment, data=form(csrf="fixture-csrf")).status_code == 401
    sessions.active.return_value = True
    assert client.post(segment, data=form(csrf="forged")).status_code == 403
    if labelling is None:
        for path in paths:
            assert client.get(path).status_code == 404
        assert client.post(segment, data=form(csrf="fixture-csrf")).status_code == 404
        assert 'href="/label"' not in client.get("/").text
        return

    labelling.refresh.return_value = 1
    labelling.recent.return_value = (shown.conversation, [])
    labelling.view.return_value = shown
    index = client.get("/label").text
    assert "Fixture &lt;chat&gt;" in index and "Withheld" not in index
    assert "1 labelled segment " in index
    assert "No messages to label" in client.get(f"/label/{scope}").text
    page = client.get(segment).text
    assert shown.digest in page and 'name="open_4_src"' in page
    assert set(re.findall(r'name="([a-z0-9_]+)"', page)) - {"viewport"} == FIELDS | {"csrf"}
    saved = client.post(segment, data=form(csrf="fixture-csrf"))
    assert saved.headers["location"] == "/label"
    for error, status in (
        (LabelUnavailable(), 404),
        (SegmentChanged(), 409),
        (InvalidLabel("Fixture refusal"), 422),
        (LabelFileError("unsafe"), 503),
    ):
        labelling.save.side_effect = error
        assert client.post(segment, data=form(csrf="fixture-csrf")).status_code == status
