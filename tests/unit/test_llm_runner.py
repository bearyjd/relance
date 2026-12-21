import asyncio
import json
import os
import socket
import sys
from pathlib import Path

import pytest

from relance.extraction import runner
from relance.extraction.subscription import MAX_INPUT, MAX_OUTPUT, CLIResponse, Provider


@pytest.mark.parametrize("provider", ["claude", "codex"])
def test_worker_runs_one_cli_with_an_empty_home(
    provider: Provider, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    synthetic = b"synthetic-subscription-credential"
    codex = b'{"auth_mode":"chatgpt","tokens":{"access_token":"synthetic"}}'
    credential = tmp_path / "credential"
    credential.write_bytes(synthetic if provider == "claude" else codex)
    credential.chmod(0o400)
    monkeypatch.setattr(runner, "SECRET", credential)
    monkeypatch.setattr(runner, "SCRATCH", tmp_path)
    monkeypatch.setenv("OPENAI_API_KEY", "fixture-excluded-from-worker")
    monkeypatch.setenv("DATABASE_URL", "fixture-excluded-from-worker")
    paths: list[Path] = []

    async def invoke(
        argv: list[str], env: dict[str, str], scratch: Path, payload: bytes
    ) -> CLIResponse:
        paths.append(scratch)
        assert payload == b'{"new":[]}'
        assert env["HOME"] == str(scratch)
        assert "OPENAI_API_KEY" not in env and "DATABASE_URL" not in env
        assert "fixture-excluded-from-worker" not in str(argv)
        if provider == "claude":
            assert argv[0] == "/usr/local/bin/claude"
            assert argv[argv.index("--tools") + 1] == ""
            assert "--no-session-persistence" in argv and "--bare" not in argv
            assert env["CLAUDE_CODE_OAUTH_TOKEN"] == synthetic.decode()
            assert "CODEX_HOME" not in env
        else:
            assert argv[0] == "/usr/local/bin/codex"
            assert "--ephemeral" in argv and "--ignore-user-config" in argv
            assert "--no-subagents" in argv and 'forced_login_method="chatgpt"' in argv
            assert "CLAUDE_CODE_OAUTH_TOKEN" not in env
            auth = Path(env["CODEX_HOME"]) / "auth.json"
            assert auth.read_bytes() == codex
            assert auth.stat().st_mode & 0o777 == 0o600
            schema = Path(argv[argv.index("--output-schema") + 1])
            assert json.loads(schema.read_text())["additionalProperties"] is False
        return CLIResponse(0, b"synthetic stdout")

    monkeypatch.setattr(runner, "invoke", invoke)
    response = asyncio.run(runner.run(provider, b'{"new":[]}', "fixture-model"))
    assert response == CLIResponse(0, b"synthetic stdout")
    assert len(paths) == 1 and not paths[0].exists()


def test_credential_and_argument_checks(tmp_path: Path) -> None:
    for bad in (b"", b"fake token", b"\xff"):
        with pytest.raises(runner.RunnerError, match="Invalid Claude"):
            runner.environment("claude", tmp_path, bad)
    for bad in (
        b"{",
        b"[]",
        b'{"auth_mode":"api_key"}',
        b'{"auth_mode":"chatgpt","OPENAI_API_KEY":"fixture","tokens":{}}',
    ):
        with pytest.raises(runner.RunnerError, match="Invalid Codex"):
            runner.environment("codex", tmp_path, bad)
    with pytest.raises(runner.RunnerError, match="model setting"):
        runner.command("claude", tmp_path, "--unsafe")
    for bad_request in (b"[]", b'{"new":[],"new":[]}', b"x" * (MAX_INPUT + 1)):
        with pytest.raises(runner.RunnerError, match="extraction request|Extraction request"):
            asyncio.run(runner.run("claude", bad_request))


@pytest.mark.parametrize(
    "ro,memory,uid,accepted",
    [
        (True, True, 10001, True),
        (False, True, 10001, False),
        (True, False, 10001, False),
        (True, True, 0, False),
    ],
)
def test_worker_requires_disposable_runtime(
    ro: bool, memory: bool, uid: int, accepted: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    root_options = "ro" if ro else "rw"
    scratch_fs = "tmpfs" if memory else "overlay"
    mounts = (
        f"1 0 0:1 / / {root_options} - overlay overlay rw\n"
        f"2 1 0:2 / {runner.SCRATCH} rw,nodev,nosuid,noexec - {scratch_fs} {scratch_fs} rw"
    )
    monkeypatch.setattr(
        Path,
        "read_text",
        lambda path: (
            mounts if path.name == "mountinfo" else "NoNewPrivs: 1\nCapBnd: 0000000000000000\n"
        ),
    )
    monkeypatch.setattr(socket, "if_nameindex", lambda: [(1, "lo")])
    monkeypatch.setattr(os, "geteuid", lambda: uid)
    monkeypatch.setattr(os, "getpid", lambda: 1)
    if accepted:
        runner.require_isolation()
    else:
        with pytest.raises(runner.RunnerError, match="hardened non-root container"):
            runner.require_isolation()


def test_argv_subprocess_pipes_and_exit_status(tmp_path: Path) -> None:
    code = (
        "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read()); "
        "sys.stderr.write('ignored'); sys.exit(4)"
    )
    result = asyncio.run(runner.invoke([sys.executable, "-c", code], {}, tmp_path, b"fixture"))
    assert result == CLIResponse(4, b"fixture")


def test_subprocess_capture_and_deadline(tmp_path: Path) -> None:
    oversized = f"import sys; sys.stdout.buffer.write(b'x' * {MAX_OUTPUT + 1})"
    with pytest.raises(runner.RunnerError, match="output exceeded"):
        asyncio.run(runner.invoke([sys.executable, "-c", oversized], {}, tmp_path, b""))
    with pytest.raises(TimeoutError):
        asyncio.run(
            runner.invoke(
                [sys.executable, "-c", "import time; time.sleep(2)"],
                {},
                tmp_path,
                b"",
                timeout=0.05,
            )
        )


def test_extra_mount_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        Path, "read_text", lambda _: "1 0 0:1 / /run/unexpected ro - overlay overlay rw"
    )
    with pytest.raises(runner.RunnerError, match="unexpected mount"):
        runner.require_isolation()


def test_cli_ignores_invalid_invocations_and_reports_generic_runtime_failure(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "argv", ["runner", "other"])
    assert runner.main() == 2
    assert "Choose the claude or codex runner" in capsys.readouterr().err

    def reject(*, require_provider_mounts: bool = False) -> None:
        assert require_provider_mounts
        raise runner.RunnerError("private synthetic detail")

    monkeypatch.setattr(sys, "argv", ["runner", "codex"])
    monkeypatch.setattr(runner, "require_isolation", reject)
    assert runner.main() == 1
    error = capsys.readouterr().err
    assert "could not complete" in error and "private synthetic detail" not in error
