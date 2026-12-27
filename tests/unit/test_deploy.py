import os
from collections.abc import Callable
from pathlib import Path
from unittest.mock import MagicMock, Mock

import pytest
from argon2 import PasswordHasher
from sqlalchemy.engine import Connection

from relance import deploy
from relance.db import backup
from relance.db.limits import LIMITS


def test_initialize_persists_separate_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(deploy, "ROOT", tmp_path)
    monkeypatch.setattr(deploy, "UID", os.getuid())
    monkeypatch.setattr(os, "fchown", lambda *_: None)
    monkeypatch.setattr(os, "chown", lambda *_: None)
    monkeypatch.setenv("RELANCE_SIGNAL_OWNER_ACI", deploy.SIMULATOR_OWNER)
    monkeypatch.setenv("RELANCE_DEPLOY_MODE", "simulator")
    monkeypatch.delenv("RELANCE_WEB_PASSWORD_HASH", raising=False)
    for folder in (
        "socket",
        "vault",
        "web-db",
        "ingest-db",
        "worker-db",
        "relay-db",
        "vault-db",
        "backup-db",
        "gateway-ingest",
        "gateway-self",
        "gateway-send",
        "gateway-discovery",
        "ingest-read",
        "web-password",
    ):
        (tmp_path / folder).mkdir()
    deploy.initialize()
    initial = {file.parent.name: file.read_bytes() for file in tmp_path.glob("*/value")}
    assert len(initial) == len(set(initial.values())) == 12
    assert "field" not in initial
    assert all(file.stat().st_mode & 0o777 == 0o400 for file in tmp_path.glob("*/value"))
    deploy.initialize()
    assert initial == {file.parent.name: file.read_bytes() for file in tmp_path.glob("*/value")}

    monkeypatch.setenv("RELANCE_SIGNAL_OWNER_ACI", "00000000-0000-4000-8000-000000000002")
    monkeypatch.setenv("RELANCE_DEPLOY_MODE", "live")
    with pytest.raises(ValueError, match="configure|Configure"):
        deploy.initialize()
    monkeypatch.setenv("RELANCE_WEB_PASSWORD_HASH", PasswordHasher().hash("synthetic verifier"))
    with pytest.raises(ValueError, match="Rotate"):
        deploy.initialize()


def test_migration_entrypoint_quotes_database_password(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[str] = []
    monkeypatch.setattr(deploy, "provision", captured.append)
    monkeypatch.setenv("POSTGRES_PASSWORD", "a /:?#")
    monkeypatch.setenv("DATABASE_URL", "")
    deploy.main("migrate")
    assert captured == ["postgresql://relance:a%20%2F%3A%3F%23@postgres/relance"]


def test_provision_reuses_only_the_bound_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(deploy, "ROOT", tmp_path)
    monkeypatch.setattr(os, "fchown", lambda *_: None)
    monkeypatch.setenv("RELANCE_DEPLOY_MODE", "simulator")
    monkeypatch.setenv("RELANCE_SIGNAL_OWNER_ACI", deploy.SIMULATOR_OWNER)
    passwords = ("web-db", "ingest-db", "worker-db", "relay-db", "vault-db", "backup-db")
    for folder in ("field", *passwords):
        (tmp_path / folder).mkdir()
    for folder in passwords:
        deploy.secret(folder).write_text("synthetic credential")

    connection = Mock()
    result = Mock()
    connection.exec_driver_sql.return_value = result
    connection.execute.return_value.scalar.return_value = None

    def migrate(
        _url: str, *, before: Callable[[Connection], None], after: Callable[[Connection], None]
    ) -> None:
        before(connection)
        after(connection)

    monkeypatch.setattr(deploy, "migrate", migrate)
    result.scalar.return_value = None
    deploy.provision("unused")
    key_path = deploy.secret("field")
    assert len(key_path.read_bytes()) == 32
    # Keeps the backups of this database apart from those of another one with the same key.
    connection.exec_driver_sql.assert_any_call(backup.IDENTIFY)

    key_path.unlink()
    result.scalar.return_value = "core.settings"
    with pytest.raises(ValueError, match="Restore the matching field key"):
        deploy.provision("unused")
    assert not key_path.exists()

    key_path.write_bytes(bytes(32))
    with pytest.raises(ValueError, match="does not match its deployment"):
        deploy.provision("unused")


@pytest.mark.parametrize("service", ["gateway", "web", "ingest", "worker", "relay", "vault"])
def test_runtime_launches_with_the_service_credential(
    service: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(deploy, "ROOT", tmp_path)
    monkeypatch.setenv("RELANCE_BIND_HOST", "127.0.0.1")
    monkeypatch.setenv("DATABASE_URL", "")
    monkeypatch.delenv("DATABASE_URL")
    credential = deploy.secret(f"{service}-db")
    if service != "gateway":
        credential.parent.mkdir()
        credential.write_text("synthetic credential")
    launch = Mock()
    monkeypatch.setattr(os, "execv", launch)
    verify = Mock()
    monkeypatch.setattr(deploy, "check_binding", verify)
    deploy.main(service)
    assert deploy.APPS[service] in launch.call_args.args[1]
    if service == "gateway":
        assert "DATABASE_URL" not in os.environ
        verify.assert_not_called()
    else:
        assert os.environ["DATABASE_URL"].startswith(f"postgresql://relance_{service}:")
        keyed = service in {"web", "ingest"}
        # A restored copy that was not released must not take in, send or write anything.
        verify.assert_called_once_with(
            os.environ["DATABASE_URL"], keyed=keyed, isolated=service in {"web", "worker"}
        )


def test_runtime_rejects_unmatched_binding(monkeypatch: pytest.MonkeyPatch) -> None:
    expected = {"mode": "simulator"}
    monkeypatch.setattr(deploy, "deployment_binding", lambda: expected)
    engine = MagicMock()
    create = Mock(return_value=engine)
    monkeypatch.setattr(deploy, "create_engine", create)
    connection = engine.connect.return_value.__enter__.return_value
    binding = connection.exec_driver_sql.return_value.scalar
    binding.return_value = {"mode": "live"}
    with pytest.raises(ValueError, match="does not match its deployment"):
        deploy.check_binding("postgresql://postgres/relance")
    binding.return_value = expected
    deploy.check_binding("postgresql://postgres/relance")
    assert create.call_args.kwargs["connect_args"] == LIMITS
    assert engine.dispose.call_count == 2


def test_a_service_without_the_field_key_still_checks_its_deployment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(deploy, "ROOT", tmp_path)  # Holds no field key.
    monkeypatch.setenv("RELANCE_DEPLOY_MODE", "simulator")
    monkeypatch.setenv("RELANCE_SIGNAL_OWNER_ACI", deploy.SIMULATOR_OWNER)
    engine = MagicMock()
    monkeypatch.setattr(deploy, "create_engine", Mock(return_value=engine))
    connection = engine.connect.return_value.__enter__.return_value
    binding = connection.exec_driver_sql.return_value.scalar
    saved = {"mode": "simulator", "owner": deploy.SIMULATOR_OWNER, "field_key_sha256": "fixture"}
    binding.return_value = saved
    deploy.check_binding("postgresql://postgres/relance", keyed=False)
    for other in ({**saved, "mode": "live"}, {**saved, "owner": "other"}, {}, None):
        binding.return_value = other
        with pytest.raises(ValueError, match="does not match its deployment"):
            deploy.check_binding("postgresql://postgres/relance", keyed=False)
    with pytest.raises(ValueError, match="Restore the matching field key"):
        deploy.check_binding("postgresql://postgres/relance")


def test_extraction_is_refused_outside_the_simulator(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RELANCE_SIGNAL_OWNER_ACI", "00000000-0000-4000-8000-000000000002")
    monkeypatch.setenv("RELANCE_DEPLOY_MODE", "live")
    monkeypatch.delenv("RELANCE_EXTRACTION", raising=False)
    assert deploy.deployment()[0] == "live"
    monkeypatch.setenv("RELANCE_EXTRACTION", "simulator")
    with pytest.raises(ValueError, match="only in the simulator"):
        deploy.deployment()
    monkeypatch.setenv("RELANCE_SIGNAL_OWNER_ACI", deploy.SIMULATOR_OWNER)
    monkeypatch.setenv("RELANCE_DEPLOY_MODE", "simulator")
    assert deploy.deployment()[0] == "simulator"
    monkeypatch.setenv("RELANCE_EXTRACTION", "true")
    with pytest.raises(ValueError, match="disabled, simulator or local"):
        deploy.deployment()


def test_the_worker_gets_extraction_rights_only_while_it_extracts() -> None:
    off, on = deploy.worker_grants(extraction=False), deploy.worker_grants(extraction=True)
    extra = on[len(off) :]
    assert on[: len(off)] == off and len(extra) == len(deploy.EXTRACTION_GRANTS)
    # Revoking comes first, because it can take column rights that the worker always has.
    revoked = off[: len(extra)]
    assert off[len(extra) :] == list(deploy.GRANTS)
    assert [
        line.replace("REVOKE ", "GRANT ").replace(" FROM ", " TO ") for line in revoked
    ] == extra
    assert all(line.endswith(" TO relance_worker") for line in extra)
    assert not any("notes" in line or "DELETE ON crm" in line for line in extra)


def test_an_extracting_worker_checks_its_field_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(deploy, "ROOT", tmp_path)
    monkeypatch.setenv("RELANCE_BIND_HOST", "127.0.0.1")
    monkeypatch.setenv("RELANCE_DEPLOY_MODE", "simulator")
    monkeypatch.setenv("RELANCE_EXTRACTION", "simulator")
    monkeypatch.setenv("DATABASE_URL", "")
    for service in ("worker", "relay"):
        credential = deploy.secret(f"{service}-db")
        credential.parent.mkdir()
        credential.write_text("synthetic credential")
        monkeypatch.setattr(os, "execv", Mock())
        verify = Mock()
        monkeypatch.setattr(deploy, "check_binding", verify)
        deploy.main(service)
        assert verify.call_args.kwargs == {
            "keyed": service == "worker",
            "isolated": service == "worker",
        }
