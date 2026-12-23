"""A live worker must hold no code that runs a model, and refuse a request to extract."""

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

START = (
    "import json, sys, relance.worker as worker; worker.from_env(); "
    "print(json.dumps(sorted(m for m in sys.modules if m.startswith('relance'))))"
)
RUNS_A_MODEL = {f"relance.extraction.{name}" for name in ("dispatch", "fake", "leases", "pipeline")}
LEAVES_THE_PROCESS = {
    f"relance.extraction.{name}"
    for name in ("egress", "http_providers", "launcher", "runner", "subscription")
}


def start(folder: Path, **settings: str) -> subprocess.CompletedProcess[str]:
    """Build the worker as a service does. Building it opens no connection."""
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
        **settings,
    }
    if "RELANCE_EXTRACTION" not in settings:
        environment.pop("RELANCE_EXTRACTION", None)
    return subprocess.run(
        [sys.executable, "-c", START], env=environment, capture_output=True, text=True
    )


def loaded(result: subprocess.CompletedProcess[str]) -> set[str]:
    assert result.returncode == 0, result.stderr
    return set(json.loads(result.stdout))


def test_a_live_worker_cannot_run_a_model(tmp_path: Path) -> None:
    assert all(importlib.util.find_spec(name) for name in RUNS_A_MODEL | LEAVES_THE_PROCESS)
    modules = loaded(start(tmp_path, RELANCE_DEPLOY_MODE="live"))
    assert "relance.worker" in modules
    assert not modules & (RUNS_A_MODEL | LEAVES_THE_PROCESS)


def test_a_live_worker_refuses_to_start_with_extraction_on(tmp_path: Path) -> None:
    refused = start(tmp_path, RELANCE_DEPLOY_MODE="live", RELANCE_EXTRACTION="simulator")
    assert refused.returncode != 0 and refused.stdout == ""
    assert "Extraction runs only in the simulator" in refused.stderr


def test_the_simulator_loads_no_provider_that_leaves_the_process(tmp_path: Path) -> None:
    modules = loaded(
        start(tmp_path, RELANCE_DEPLOY_MODE="simulator", RELANCE_EXTRACTION="simulator")
    )
    assert modules >= RUNS_A_MODEL
    assert not modules & LEAVES_THE_PROCESS
