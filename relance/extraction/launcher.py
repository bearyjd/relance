"""Host-side entry point for the bounded one-request Podman worker."""

import asyncio
import logging
import os
import re
import stat
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from . import egress, runner
from .subscription import (
    CLIRequest,
    CLIResponse,
    Provider,
    ProviderInterrupted,
    ProviderUnavailable,
)

LOG = logging.getLogger(__name__)
IMAGE_ID = re.compile(r"sha256:[a-f0-9]{64}")


def launch_command(
    image: str, provider: Provider, secret: Path, proxy: Path, name: str
) -> list[str]:
    if not IMAGE_ID.fullmatch(image):
        raise ValueError("Use the local worker image's immutable SHA-256 ID")
    if any(":" in str(path) or "\n" in str(path) for path in (secret, proxy)):
        raise ValueError("Invalid provider mount path")
    return [
        "/usr/bin/podman",
        "--remote=false",
        "run",
        "--pull=never",
        "--rm",
        "--name",
        name,
        "--interactive",
        "--network=none",
        "--pid=private",
        "--ipc=none",
        "--uts=private",
        "--cgroupns=private",
        "--userns=keep-id:uid=10001,gid=10001",
        "--user=10001:10001",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--read-only",
        "--read-only-tmpfs=false",
        "--log-driver=none",
        "--timeout=85",
        "--pids-limit=64",
        "--memory=768m",
        "--cpus=1",
        "--tmpfs=/run/relance-llm:rw,nodev,nosuid,noexec,mode=1777,size=64m",
        "--env",
        f"RELANCE_HOST_NETNS={os.readlink('/proc/self/ns/net')}",
        "--volume",
        f"{secret}:{runner.SECRET}:ro,private",
        "--volume",
        f"{proxy}:{runner.EGRESS_SOCKET}:ro,private",
        image,
        provider,
    ]


async def remove_worker(
    exchange: asyncio.Task[CLIResponse], env: dict[str, str], scratch: Path, name: str
) -> None:
    engine = ["/usr/bin/podman", "--remote=false"]
    remove = [*engine, "rm", "--force", "--ignore", "--time=1", name]
    try:
        async with asyncio.timeout(12):
            try:
                await runner.invoke(remove, env, scratch, b"", timeout=4)
            except (OSError, runner.RunnerError, TimeoutError):
                pass
            finally:
                exchange.cancel()
                await asyncio.gather(exchange, return_exceptions=True)
            # A first removal can race with registration during Podman startup.
            # Check again only after the local controller has settled.
            result = await runner.invoke(remove, env, scratch, b"", timeout=4)
            absence = await runner.invoke(
                [*engine, "container", "exists", name], env, scratch, b"", timeout=2
            )
            if result.exit_code != 0 or absence.exit_code != 1:
                raise runner.RunnerError("Worker removal could not be confirmed")
    except (OSError, runner.RunnerError, TimeoutError):
        LOG.warning(
            "Could not confirm isolated worker removal",
            extra={"event": "worker_removal_unconfirmed"},
        )


class PodmanTransport:
    """A local, rootless launcher. The worker never receives the engine socket."""

    def __init__(self, image: str, credential_files: dict[Provider, Path]) -> None:
        if not IMAGE_ID.fullmatch(image):
            raise ValueError("Use the local worker image's immutable SHA-256 ID")
        self._image = image
        self._credentials = dict(credential_files)

    async def __call__(self, request: CLIRequest, /) -> CLIResponse:
        configured = self._credentials.get(request.provider)
        if configured is None:
            raise ProviderUnavailable("No credential configured for this provider")
        try:
            secret = configured.resolve(strict=True)
            info = secret.stat()
        except OSError:
            raise ProviderUnavailable("Provider credential is unavailable") from None
        if (
            os.geteuid() == 0
            or stat.S_IMODE(info.st_mode) != 0o400
            or not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
        ):
            raise ProviderInterrupted(
                "The worker requires a private, owner-readable credential file"
            )
        env = {
            key: os.environ[key] for key in ("HOME", "USER", "XDG_RUNTIME_DIR") if key in os.environ
        }
        env["PATH"] = "/usr/bin:/bin"
        try:
            with TemporaryDirectory(prefix="relance-egress-") as folder:
                scratch = Path(folder)
                proxy = scratch / "provider.sock"
                name = f"relance-llm-{uuid4().hex}"
                argv = launch_command(self._image, request.provider, secret, proxy, name)
                async with egress.listener(request.provider, proxy):
                    exchange = asyncio.create_task(
                        runner.invoke(argv, env, scratch, request.input_json, timeout=88)
                    )
                    try:
                        async with asyncio.timeout(82):
                            return await asyncio.shield(exchange)
                    except (OSError, runner.RunnerError, TimeoutError, asyncio.CancelledError):
                        cleanup = asyncio.create_task(remove_worker(exchange, env, scratch, name))
                        interrupted = False
                        while not cleanup.done():
                            try:
                                await asyncio.shield(cleanup)
                            except asyncio.CancelledError:
                                interrupted = True
                        if interrupted:
                            raise asyncio.CancelledError from None
                        raise

        except (OSError, runner.RunnerError, TimeoutError):
            raise ProviderInterrupted(
                "The isolated worker exchange could not be verified"
            ) from None
