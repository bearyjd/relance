"""One-request CLI worker for the dedicated Relance LLM container."""

import asyncio
import json
import os
import re
import signal
import socket
import stat
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from tempfile import TemporaryDirectory

from relance.json_wire import decode_wire

from .egress import close, relay
from .output import ExtractionOutput
from .subscription import EXTRACTION_PROMPT, MAX_INPUT, MAX_OUTPUT, CLIResponse, Provider

SECRET = Path("/run/secrets/relance_provider_auth")
SCRATCH = Path("/run/relance-llm")
EGRESS_SOCKET = Path("/run/relance-egress.sock")
MAX_CREDENTIAL = 64 * 1024
MODEL = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,79}")


SCRATCH_CAPACITY = 64 * 1024 * 1024
PODMAN_MOUNTS = {
    "/dev": {"tmpfs"},
    "/dev/mqueue": {"mqueue"},
    "/dev/pts": {"devpts"},
    "/dev/shm": {"tmpfs"},  # noqa: S108 - inspecting mount metadata only
    "/proc": {"proc"},
    "/sys": {"sysfs"},
    "/sys/fs/cgroup": {"cgroup", "cgroup2"},
}
DEVICE_FILES = {
    "/dev/full",
    "/dev/null",
    "/dev/random",
    "/dev/tty",
    "/dev/urandom",
    "/dev/zero",
}
MASKED_KERNEL_PATHS = {
    "/proc/acpi",
    "/proc/asound",
    "/proc/bus",
    "/proc/fs",
    "/proc/interrupts",
    "/proc/irq",
    "/proc/kcore",
    "/proc/keys",
    "/proc/latency_stats",
    "/proc/scsi",
    "/proc/sys",
    "/proc/sysrq-trigger",
    "/proc/timer_list",
    "/sys/firmware",
    "/sys/devices/virtual/powercap",
}
CPU_MASK = re.compile(r"/sys/devices/system/cpu/cpu[0-9]+/thermal_throttle")


class RunnerError(RuntimeError):
    """A generic worker failure safe to report without model or credential text."""


def require_isolation(*, require_provider_mounts: bool = False) -> None:
    root_read_only = False
    scratch_is_memory = False
    provider_mounts = {str(SECRET), str(EGRESS_SOCKET)}
    system_files = {
        "/etc/hosts",
        "/etc/hostname",
        "/etc/resolv.conf",
        "/etc/passwd",
        "/etc/group",
        "/run/.containerenv",
    }
    for entry in Path("/proc/self/mountinfo").read_text().splitlines():
        fields = entry.split()
        target = fields[4]
        options = set(fields[5].split(","))
        filesystem = fields[fields.index("-") + 1]
        if target == "/":
            root_read_only = "ro" in options
        elif target == str(SCRATCH):
            scratch_is_memory = filesystem == "tmpfs" and {"nodev", "nosuid", "noexec"} <= options
        elif target in system_files or target in provider_mounts:
            if "ro" not in options:
                raise RunnerError("The LLM runner received an unexpected writable mount")
            provider_mounts.discard(target)
        elif filesystem in PODMAN_MOUNTS.get(target, ()):
            continue
        elif target in DEVICE_FILES and filesystem in {"tmpfs", "devtmpfs"}:
            continue
        elif (
            "ro" in options
            and (target in MASKED_KERNEL_PATHS or CPU_MASK.fullmatch(target))
            and filesystem in {"tmpfs", "devtmpfs", "proc"}
        ):
            continue
        else:
            raise RunnerError("The LLM runner received an unexpected mount")
    status = dict(line.split(":", 1) for line in Path("/proc/self/status").read_text().splitlines())
    if (
        os.geteuid() == 0
        or os.getpid() != 1
        or not root_read_only
        or not scratch_is_memory
        or status.get("NoNewPrivs", "").strip() != "1"
        or status.get("CapBnd", "").strip() != "0000000000000000"
        or {name for _, name in socket.if_nameindex()} != {"lo"}
    ):
        raise RunnerError(
            "The LLM runner requires a hardened non-root container with loopback-only networking"
        )
    if require_provider_mounts and provider_mounts:
        raise RunnerError("The LLM runner requires read-only credential and proxy mounts")
    if require_provider_mounts:
        capacity = os.statvfs(SCRATCH)
        if (
            not stat.S_ISSOCK(EGRESS_SOCKET.lstat().st_mode)
            or not stat.S_ISREG(SECRET.lstat().st_mode)
            or not 0 < capacity.f_blocks * capacity.f_frsize <= SCRATCH_CAPACITY
        ):
            raise RunnerError("Invalid worker credential, proxy socket, or scratch mount")
    if require_provider_mounts and (
        os.readlink("/proc/self/ns/pid") != os.readlink("/proc/1/ns/pid")
        or not os.environ.get("RELANCE_HOST_NETNS")
        or os.readlink("/proc/self/ns/net") == os.environ["RELANCE_HOST_NETNS"]
    ):
        raise RunnerError("The LLM runner requires private PID and network namespaces")


@asynccontextmanager
async def loopback_proxy(provider: Provider) -> AsyncIterator[str]:
    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            upstream_in, upstream_out = await asyncio.open_unix_connection(EGRESS_SOCKET)
            try:
                upstream_out.write(provider.encode("ascii") + b"\n")
                await upstream_out.drain()
                await relay(reader, writer, upstream_in, upstream_out)
            finally:
                await close(upstream_out)
        except (OSError, ExceptionGroup):
            pass
        finally:
            await close(writer)

    # The only interface is the private loopback inside the worker namespace.
    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    async with server:
        if not server.sockets:
            raise RunnerError("Could not open the private proxy listener")
        port = server.sockets[0].getsockname()[1]
        yield f"http://127.0.0.1:{port}"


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
    try:
        async with asyncio.timeout(timeout):
            _, output = await asyncio.gather(writer, reader)
            exit_code = await process.wait()
    finally:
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
    info = SECRET.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise RunnerError("The provider secret must be private to the worker user")
    with SECRET.open("rb") as source:
        credential = source.read(MAX_CREDENTIAL + 1)
    if len(credential) > MAX_CREDENTIAL:
        raise RunnerError("Provider credential exceeded its size limit")
    with TemporaryDirectory(prefix="relance-llm-", dir=SCRATCH) as folder:
        scratch = Path(folder)
        env = environment(provider, scratch, credential)
        async with loopback_proxy(provider) as proxy_url:
            env.update(
                HTTPS_PROXY=proxy_url,
                HTTP_PROXY=proxy_url,
                https_proxy=proxy_url,
                http_proxy=proxy_url,
            )
            return await invoke(command(provider, scratch, model), env, scratch, payload)


def main() -> int:
    if sys.argv[1:] not in (["claude"], ["codex"]):
        print("Choose the claude or codex runner", file=sys.stderr)
        return 2
    provider: Provider = "claude" if sys.argv[1] == "claude" else "codex"
    try:
        require_isolation(require_provider_mounts=True)
        payload = sys.stdin.buffer.read(MAX_INPUT + 1)
        result = asyncio.run(run(provider, payload, os.environ.get("RELANCE_LLM_MODEL")))
        sys.stdout.buffer.write(result.stdout)
        return result.exit_code if 0 <= result.exit_code <= 125 else 1
    except (OSError, RunnerError, TimeoutError):
        print("The isolated LLM worker could not complete the request", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
