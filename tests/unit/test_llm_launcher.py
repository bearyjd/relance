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
            "--ipc=private",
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
