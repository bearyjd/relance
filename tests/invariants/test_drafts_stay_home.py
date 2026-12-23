"""`draft N` reaches no network provider, and a live deployment never writes a draft."""

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from relance.relay.actions import CommandRunner
from relance.relay.commands import Command, Verb

LIST = "import json, sys; print(json.dumps(sorted(m for m in sys.modules if m[:7] == 'relance')))"
RELAY = "import relance.relay.app as relay; relay.from_env(); " + LIST
WORKER = "import relance.worker as worker; worker.from_env(); " + LIST
LEAVES_THE_PROCESS = {
    f"relance.extraction.{name}"
    for name in ("egress", "http_providers", "launcher", "runner", "subscription")
}
RUNS_A_MODEL = {f"relance.extraction.{name}" for name in ("drafts", "fake", "pipeline")}


def start(folder: Path, script: str, **settings: str) -> subprocess.CompletedProcess[str]:
    """Build a service as its entry point does. Building it opens no connection."""
    token, key = folder / "token", folder / "key"
    if not key.exists():
        token.write_text("synthetic")
        key.write_bytes(bytes(32))
        key.chmod(0o400)
    environment = {
        **os.environ,
        "DATABASE_URL": "postgresql://unused.invalid/unused",
        "RELANCE_INGEST_ORIGIN": "http://ingest:8000",
        "RELANCE_INGEST_READ_TOKEN_FILE": str(token),
        "RELANCE_FIELD_KEY_FILE": str(key),
        "RELANCE_GATEWAY_ORIGIN": "http://gateway:8000",
        "RELANCE_GATEWAY_SELF_TOKEN_FILE": str(token),
        "RELANCE_GATEWAY_SEND_TOKEN_FILE": str(token),
        "RELANCE_SIGNAL_OWNER_ACI": "00000000-0000-4000-8000-000000000001",
        **settings,
    }
    if "RELANCE_EXTRACTION" not in settings:
        environment.pop("RELANCE_EXTRACTION", None)
    return subprocess.run(
        [sys.executable, "-c", script], env=environment, capture_output=True, text=True
    )


def loaded(result: subprocess.CompletedProcess[str]) -> set[str]:
    assert result.returncode == 0, result.stderr
    return set(json.loads(result.stdout))


def test_the_simulator_writes_drafts_without_a_provider_that_leaves_the_process(
    tmp_path: Path,
) -> None:
    assert all(importlib.util.find_spec(name) for name in LEAVES_THE_PROCESS | RUNS_A_MODEL)
    settings = {"RELANCE_DEPLOY_MODE": "simulator", "RELANCE_EXTRACTION": "simulator"}
    worker = loaded(start(tmp_path, WORKER, **settings))
    assert worker >= RUNS_A_MODEL and not worker & LEAVES_THE_PROCESS
    relay = loaded(start(tmp_path, RELAY, **settings))
    assert "relance.relay.drafts" in relay
    assert not relay & (LEAVES_THE_PROCESS | RUNS_A_MODEL)


@pytest.mark.parametrize("script", [RELAY, WORKER])
def test_a_live_service_loads_no_model_and_refuses_the_setting(tmp_path: Path, script: str) -> None:
    modules = loaded(start(tmp_path, script, RELANCE_DEPLOY_MODE="live"))
    assert not modules & (LEAVES_THE_PROCESS | RUNS_A_MODEL)
    refused = start(tmp_path, script, RELANCE_DEPLOY_MODE="live", RELANCE_EXTRACTION="simulator")
    assert refused.returncode != 0 and refused.stdout == ""
    assert "Extraction runs only in the simulator" in refused.stderr


def test_drafts_are_unavailable_unless_turned_on() -> None:
    # The address does not exist: the answer needs no database, so nothing is recorded either.
    runner = CommandRunner("postgresql://unused.invalid/unused", "https://relance.example")
    assert runner.run(Command(Verb.DRAFT, ref=12), ()).text == "Drafts are unavailable."
