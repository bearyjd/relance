import asyncio
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from relance.extraction import launcher, runner
from relance.extraction.subscription import (
    CLIRequest,
    CLIResponse,
    ProviderInterrupted,
    ProviderUnavailable,
)

IMAGE = "sha256:" + "a" * 64
REQUEST = CLIRequest("claude", "fixed instructions", "schema", b"{}")


def test_launcher_uses_fixed_container_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "excluded-fixture-key")
    credential = tmp_path / "fixture"
    credential.write_text("synthetic credential")
    credential.chmod(0o400)
    sockets: list[Path] = []

    async def invoke(
        argv: list[str], env: dict[str, str], scratch: Path, payload: bytes, *, timeout: float
    ) -> CLIResponse:
        assert argv[:3] == ["/usr/bin/podman", "--remote=false", "run"]
        assert set(argv) >= {
            "--network=none",
            "--pid=private",
            "--ipc=none",
            "--cap-drop=ALL",
            "--user=10001:10001",
            "--timeout=85",
            "--read-only",
            "--log-driver=none",
        }
        assert argv[-2:] == [IMAGE, "claude"]
        assert argv.count("--volume") == 2
        assert ":/run/secrets/relance_provider_auth:ro,private" in " ".join(argv)
        assert ":/run/relance-egress.sock:ro,private" in " ".join(argv)
        assert "OPENAI_API_KEY" not in env
        assert payload == b"{}" and timeout == 88
        socket = scratch / "provider.sock"
        assert socket.is_socket()
        sockets.append(socket)
        return CLIResponse(0, b"fixture")

    monkeypatch.setattr(runner, "invoke", invoke)
    assert asyncio.run(
        launcher.PodmanTransport(IMAGE, {"claude": credential})(REQUEST)
    ) == CLIResponse(0, b"fixture")
    assert not sockets[0].exists()


def test_launcher_fails_closed_on_unavailable_or_unsafe_configuration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(ValueError, match="immutable"):
        launcher.PodmanTransport("mutable-tag", {})
    process = AsyncMock()
    monkeypatch.setattr(runner, "invoke", process)
    with pytest.raises(ProviderUnavailable, match="No credential"):
        asyncio.run(launcher.PodmanTransport(IMAGE, {})(REQUEST))
    credential = tmp_path / "fixture"
    credential.write_text("synthetic credential")
    credential.chmod(0o644)
    with pytest.raises(ProviderInterrupted, match="owner-readable"):
        asyncio.run(launcher.PodmanTransport(IMAGE, {"claude": credential})(REQUEST))
    process.assert_not_called()


def test_cancelling_an_exchange_removes_its_named_container(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    credential = tmp_path / "fixture"
    credential.write_text("synthetic credential")
    credential.chmod(0o400)
    process = AsyncMock(
        side_effect=[
            asyncio.CancelledError,
            CLIResponse(0, b""),
            CLIResponse(0, b""),
            CLIResponse(1, b""),
        ]
    )
    monkeypatch.setattr(runner, "invoke", process)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(launcher.PodmanTransport(IMAGE, {"claude": credential})(REQUEST))

    launch, removal, final_removal, absence = process.await_args_list
    launch_args = launch.args[0]
    name = launch_args[launch_args.index("--name") + 1]
    assert name.startswith("relance-llm-")
    assert removal.args[0] == [
        "/usr/bin/podman",
        "--remote=false",
        "rm",
        "--force",
        "--ignore",
        "--time=1",
        name,
    ]
    assert final_removal == removal
    assert absence.args[0][-3:] == ["container", "exists", name]
    assert removal.kwargs["timeout"] == 4


def test_host_cancellation_removes_worker_before_stopping_its_controller(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    credential = tmp_path / "fixture"
    credential.write_text("synthetic credential")
    credential.chmod(0o400)

    async def exercise() -> None:
        started = asyncio.Event()
        order: list[str] = []
        during_removal = asyncio.Event()
        proceed = asyncio.Event()
        registered = False

        async def invoke(*args: object, **_kwargs: object) -> CLIResponse:
            command = args[0]
            assert isinstance(command, list)
            nonlocal registered
            if command[2] == "rm":
                order.append("remove")
                if order == ["remove"]:
                    during_removal.set()
                    await proceed.wait()
                registered = False
                return CLIResponse(0, b"")
            if command[2:4] == ["container", "exists"]:
                order.append("absence check")
                return CLIResponse(0 if registered else 1, b"")
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                registered = True
                order.append("controller stopped")
            raise AssertionError("The controller was expected to be cancelled")

        monkeypatch.setattr(runner, "invoke", invoke)
        transport = launcher.PodmanTransport(IMAGE, {"claude": credential})
        task = asyncio.create_task(transport(REQUEST))
        await started.wait()
        task.cancel()
        await during_removal.wait()
        task.cancel()
        proceed.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert order == ["remove", "controller stopped", "remove", "absence check"]
        assert not registered

    asyncio.run(exercise())


def test_engine_removal_failure_preserves_generic_exchange_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    credential = tmp_path / "fixture"
    credential.write_text("synthetic credential")
    credential.chmod(0o400)
    process = AsyncMock(
        side_effect=[
            TimeoutError,
            CLIResponse(4, b""),
            CLIResponse(4, b"synthetic engine details"),
            CLIResponse(0, b""),
        ]
    )
    monkeypatch.setattr(runner, "invoke", process)

    with pytest.raises(ProviderInterrupted, match="could not be verified") as failure:
        asyncio.run(launcher.PodmanTransport(IMAGE, {"claude": credential})(REQUEST))

    assert "Could not confirm isolated worker removal" in caplog.text
    assert "synthetic engine details" not in caplog.text
    assert "synthetic engine details" not in str(failure.value)
