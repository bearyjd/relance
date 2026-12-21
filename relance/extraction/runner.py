"""One-request CLI worker for the dedicated Relance LLM container."""

import asyncio
import json
import os
import re
import signal
import sys
from contextlib import suppress
from pathlib import Path
from tempfile import TemporaryDirectory

from relance.json_wire import decode_wire

from .output import ExtractionOutput
from .subscription import EXTRACTION_PROMPT, MAX_INPUT, MAX_OUTPUT, CLIResponse, Provider

SECRET = Path("/run/secrets/relance_provider_auth")
SCRATCH = Path("/run/relance-llm")
MAX_CREDENTIAL = 64 * 1024
MODEL = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,79}")


class RunnerError(RuntimeError):
    """A generic worker failure safe to report without model or credential text."""


def require_isolation() -> None:
    root_read_only = False
    scratch_is_memory = False
    for entry in Path("/proc/self/mountinfo").read_text().splitlines():
        fields = entry.split()
        if fields[4] == "/":
            root_read_only = "ro" in fields[5].split(",")
        if fields[4] == str(SCRATCH):
            scratch_is_memory = fields[fields.index("-") + 1] == "tmpfs"
    if os.geteuid() == 0 or not root_read_only or not scratch_is_memory:
        raise RunnerError(
            "The LLM runner requires a non-root user, read-only root, and private tmpfs"
        )


def environment(provider: Provider, scratch: Path, credential: bytes) -> dict[str, str]:
    env = {
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "LANG": "C.UTF-8",
        "HOME": str(scratch),
        "TMPDIR": str(scratch),
        "XDG_CONFIG_HOME": str(scratch / "config"),
        "XDG_CACHE_HOME": str(scratch / "cache"),
        "XDG_DATA_HOME": str(scratch / "data"),
        "XDG_STATE_HOME": str(scratch / "state"),
        "NO_COLOR": "1",
    }
    if provider == "claude":
        try:
            token = credential.decode("ascii").rstrip("\r\n")
        except UnicodeError:
            raise RunnerError("Invalid Claude subscription token") from None
        if not token or any(not 33 <= ord(char) <= 126 for char in token):
            raise RunnerError("Invalid Claude subscription token")
        env["CLAUDE_CODE_OAUTH_TOKEN"] = token
        env["CLAUDE_CONFIG_DIR"] = str(scratch / "claude")
        env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] = "1"
    else:
        try:
            auth = decode_wire(credential)
        except (ValueError, RecursionError):
            raise RunnerError("Invalid Codex subscription credential") from None
        if (
            not isinstance(auth, dict)
            or auth.get("auth_mode") != "chatgpt"
            or auth.get("OPENAI_API_KEY") is not None
            or not isinstance(auth.get("tokens"), dict)
        ):
            raise RunnerError("Invalid Codex subscription credential")
        home = scratch / "codex"
        home.mkdir(mode=0o700)
        auth_file = home / "auth.json"
        auth_file.touch(mode=0o600, exist_ok=False)
        auth_file.write_bytes(credential)
        env["CODEX_HOME"] = str(home)
    return env


def command(provider: Provider, scratch: Path, model: str | None) -> list[str]:
    if model is not None and not MODEL.fullmatch(model):
        raise RunnerError("Invalid LLM model setting")
    schema = json.dumps(ExtractionOutput.model_json_schema(), separators=(",", ":"))
    if provider == "claude":
        return [
            "/usr/local/bin/claude",
            "-p",
            "--model",
            model or "claude-opus-5-5",
            "--output-format",
            "stream-json",
            "--verbose",
            "--tools",
            "",
            "--safe-mode",
            "--setting-sources",
            "",
            "--strict-mcp-config",
            "--mcp-config",
            '{"mcpServers":{}}',
            "--disable-slash-commands",
            "--permission-mode",
            "dontAsk",
            "--no-session-persistence",
            "--system-prompt",
            f"{EXTRACTION_PROMPT}\nSchema: {schema}",
        ]
    schema_file = scratch / "schema.json"
    schema_file.write_text(schema, encoding="utf-8")
    argv = [
        "/usr/local/bin/codex",
        "exec",
        "--json",
        "--ephemeral",
        "--ignore-user-config",
        "--ignore-rules",
        "--sandbox",
        "read-only",
        "--skip-git-repo-check",
        "--no-subagents",
        "-c",
        'approval_policy="never"',
        "-c",
        'web_search="disabled"',
        "-c",
        "mcp_servers={}",
        "-c",
        'forced_login_method="chatgpt"',
        "-c",
        'cli_auth_credentials_store="file"',
        "--output-schema",
        str(schema_file),
    ]
    for feature in (
        "apps",
        "browser_use",
        "hooks",
        "multi_agent",
        "plugins",
        "shell_tool",
        "unified_exec",
    ):
        argv.extend(("--disable", feature))
    if model is not None:
        argv.extend(("--model", model))
    argv.append(EXTRACTION_PROMPT)
    return argv


async def capture(stdout: asyncio.StreamReader) -> bytes:
    chunks = bytearray()
    while chunk := await stdout.read(64 * 1024):
        if len(chunks) + len(chunk) > MAX_OUTPUT:
            raise RunnerError("Provider output exceeded its size limit")
        chunks.extend(chunk)
    return bytes(chunks)


async def submit(stdin: asyncio.StreamWriter, payload: bytes) -> None:
    with suppress(BrokenPipeError, ConnectionResetError):
        stdin.write(payload)
        await stdin.drain()
    stdin.close()


async def invoke(
    argv: list[str], env: dict[str, str], scratch: Path, payload: bytes, *, timeout: float = 75
) -> CLIResponse:
    process = await asyncio.create_subprocess_exec(  # noqa: S603 - fixed vendor executables, no shell
        *argv,
        cwd=scratch,
        env=env,
        start_new_session=True,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    if process.stdin is None or process.stdout is None:
        process.kill()
        await process.wait()
        raise RunnerError("The CLI runner could not open its private pipes")
    writer = asyncio.create_task(submit(process.stdin, payload))
    reader = asyncio.create_task(capture(process.stdout))
    finished = False
    try:
        async with asyncio.timeout(timeout):
            _, output = await asyncio.gather(writer, reader)
            exit_code = await process.wait()
            finished = True
    finally:
        if not finished:
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
        writer.cancel()
        reader.cancel()
        await asyncio.gather(writer, reader, return_exceptions=True)
        process.stdin.close()
        # Drain the pipe after killing the child so asyncio can finish closing the transport.
        with suppress(TimeoutError):
            async with asyncio.timeout(2):
                while await process.stdout.read(64 * 1024):
                    pass
                await process.wait()
    return CLIResponse(exit_code, output)


async def run(provider: Provider, payload: bytes, model: str | None = None) -> CLIResponse:
    if len(payload) > MAX_INPUT:
        raise RunnerError("Extraction request exceeded its size limit")
    try:
        request = decode_wire(payload)
    except (ValueError, RecursionError):
        raise RunnerError("Expected a JSON extraction request") from None
    if not isinstance(request, dict):
        raise RunnerError("Expected a JSON extraction request")
    with SECRET.open("rb") as source:
        credential = source.read(MAX_CREDENTIAL + 1)
    if len(credential) > MAX_CREDENTIAL:
        raise RunnerError("Provider credential exceeded its size limit")
    with TemporaryDirectory(prefix="relance-llm-", dir=SCRATCH) as folder:
        scratch = Path(folder)
        env = environment(provider, scratch, credential)
        return await invoke(command(provider, scratch, model), env, scratch, payload)


def main() -> int:
    if sys.argv[1:] not in (["claude"], ["codex"]):
        print("Choose the claude or codex runner", file=sys.stderr)
        return 2
    provider: Provider = "claude" if sys.argv[1] == "claude" else "codex"
    try:
        require_isolation()
        payload = sys.stdin.buffer.read(MAX_INPUT + 1)
        result = asyncio.run(run(provider, payload, os.environ.get("RELANCE_LLM_MODEL")))
        sys.stdout.buffer.write(result.stdout)
        return result.exit_code if 0 <= result.exit_code <= 125 else 1
    except (OSError, RunnerError, TimeoutError):
        print("The isolated LLM worker could not complete the request", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
