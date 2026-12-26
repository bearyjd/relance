"""The simulated phone the demo uses. What it delivers must read as Signal to the gateway."""

import importlib
import json
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest

from relance.relay.gateway.signal import classify

ROOT = Path(__file__).resolve().parents[2]
FAKE = ROOT / "tools" / "fake-signal"
OWNER = "00000000-0000-4000-8000-000000000001"


@pytest.fixture
def phone_module(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.syspath_prepend(str(FAKE))
    return importlib.import_module("phone")


@pytest.fixture
def server(tmp_path: Path) -> Iterator[Path]:
    path = tmp_path / "signal.sock"
    process = subprocess.Popen(
        [sys.executable, str(FAKE / "server.py"), "--socket", str(path), "--mode", "silent"]
        + ["--phone", str(tmp_path)]
    )
    for _ in range(200):
        if (tmp_path / "inbox.jsonl").exists():
            break
        time.sleep(0.02)
    try:
        yield tmp_path
    finally:
        process.send_signal(signal.SIGINT)
        assert process.wait(timeout=5) == 0


def call(stream: Any, method: str, **params: object) -> dict[str, Any]:
    request = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    stream.write(json.dumps(request).encode() + b"\n")
    stream.flush()
    while True:
        frame: dict[str, Any] = json.loads(stream.readline())
        if frame.get("id") == 1:
            return frame


def test_what_the_phone_delivers_is_classified_as_signal(phone_module: Any) -> None:
    lines = (ROOT / "eval" / "synthetic" / "corpus.jsonl").read_text().splitlines()[:40]
    rows = [json.loads(line) for line in lines]
    owner = str(UUID(OWNER))
    streams = []
    for row in rows:
        for event in phone_module.envelopes(row):
            classified = classify(event, owner, {owner})
            assert classified is not None
            streams.append(classified[0])
    assert streams == ["ingest"] * sum(len(row["messages"]) for row in rows)
    typed = classify(phone_module.note_to_self("done 12"), owner, {owner})
    assert typed is not None and typed[0] == "self"
    assert typed[1]["dataMessage"]["message"] == "done 12"


def test_typed_text_waits_for_a_receiver(server: Path, phone_module: Any) -> None:
    event = phone_module.note_to_self("open")
    phone_module.arrive(server, [event])
    time.sleep(0.2)
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(5)
        client.connect(str(server / "signal.sock"))
        stream = client.makefile("rwb")
        subscription = call(stream, "subscribeReceive")["result"]
        params = json.loads(stream.readline())["params"]
    assert params == {"subscription": subscription, "result": {"account": OWNER, "envelope": event}}


def test_every_attempt_to_deliver_is_recorded_and_audited(server: Path, phone_module: Any) -> None:
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(5)
        client.connect(str(server / "signal.sock"))
        stream = client.makefile("rwb")
        call(stream, "version")
        assert phone_module.requests(server) == []
        call(stream, "send", noteToSelf=True, message="Relance: Example")
        assert all(map(phone_module.to_self, phone_module.requests(server)))
        assert "error" in call(stream, "send", noteToSelf=True, message="x", recipient=["other"])
        assert "error" in call(stream, "sendReaction", emoji="x")
    record = phone_module.requests(server)
    assert [phone_module.to_self(entry) for entry in record] == [True, False, False]
    audit = subprocess.run(
        [sys.executable, str(FAKE / "phone.py"), "--folder", str(server), "audit"],
        capture_output=True,
        text=True,
    )
    assert audit.returncode != 0 and "2 of 3 requests were not to self" in audit.stderr


SEND = {"jsonrpc": "2.0", "method": "send", "params": {"recipient": ["other"], "message": "x"}}


@pytest.mark.parametrize(
    "line",
    [
        json.dumps(SEND).encode(),  # signal-cli runs it and only drops the answer
        json.dumps([SEND]).encode(),
        json.dumps([{**SEND, "id": 2}]).encode(),
        json.dumps({**SEND, "id": 2, "params": ["other"]}).encode(),
        json.dumps({**SEND, "id": 2, "jsonrpc": "1.0"}).encode(),
        json.dumps({**SEND, "id": [2]}).encode(),
        json.dumps(SEND).encode() + b" {}",  # signal-cli reads the first value
        b'{"id": ' + b"1" * 5000 + b"}",
        b"[" * 20_000 + b"]" * 20_000,
        b"\xff",
        json.dumps({**SEND, "params": {"message": "x" * 70_000}}).encode(),
    ],
    ids=[
        "no-id",
        "batch",
        "batch-with-id",
        "list-params",
        "old-protocol",
        "bad-id",
        "trailing-value",
        "huge-number",
        "deep-nesting",
        "not-utf8",
        "over-long",
    ],
)
def test_a_request_the_double_does_not_run_fails_the_audit(
    server: Path, phone_module: Any, line: bytes
) -> None:
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(5)
        client.connect(str(server / "signal.sock"))
        stream = client.makefile("rwb")
        call(stream, "send", noteToSelf=True, message="Relance: Example")
        stream.write(line + b"\n")
        stream.flush()
    deadline = time.monotonic() + 5
    while len(phone_module.requests(server)) < 2 and time.monotonic() < deadline:
        time.sleep(0.02)
    assert [phone_module.to_self(entry) for entry in phone_module.requests(server)] == [True, False]
    audit = subprocess.run(
        [sys.executable, str(FAKE / "phone.py"), "--folder", str(server), "audit"],
        capture_output=True,
        text=True,
    )
    assert audit.returncode != 0 and "1 of 2 requests were not to self" in audit.stderr
