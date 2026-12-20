import os
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from relance.db.fields import FieldProtector, InvalidProtectedField


def test_secret_file_and_encrypted_field_round_trip(tmp_path: Path) -> None:
    secret = tmp_path / "test-key"
    secret.write_bytes(AESGCM.generate_key(bit_length=256))
    secret.chmod(0o400)
    protector = FieldProtector.from_file(secret)
    message = uuid4()
    text = "Synthetic example with accents é and emoji ✅"
    ciphertext = protector.protect("message", message, text)
    assert ciphertext != protector.protect("message", message, text)
    assert protector.reveal("message", message, ciphertext, key_version=1) == text


def test_field_binding_and_generic_decryption_error() -> None:
    protector = FieldProtector(AESGCM.generate_key(bit_length=256))
    row = uuid4()
    ciphertext = protector.protect("correction_input", row, "")
    assert protector.reveal("correction_input", row, ciphertext, key_version=1) == ""
    for version, bound_row in ((2, row), (1, uuid4())):
        with pytest.raises(InvalidProtectedField, match="stored field could not be read"):
            protector.reveal("correction_input", bound_row, ciphertext, key_version=version)
    with pytest.raises(InvalidProtectedField):
        protector.reveal("correction_wrong", row, ciphertext, key_version=1)
    with pytest.raises(InvalidProtectedField):
        protector.reveal("correction_input", row, ciphertext[:12], key_version=1)


def test_invalid_key_length_rejected() -> None:
    with pytest.raises(ValueError, match="32 bytes"):
        FieldProtector(b"synthetic short key")


def test_field_key_requires_private_file(tmp_path: Path) -> None:
    key = tmp_path / "test-key"
    key.write_bytes(AESGCM.generate_key(bit_length=256))
    key.chmod(0o644)
    with pytest.raises(ValueError, match="private"):
        FieldProtector.from_file(key)


def test_invalid_text_fails_without_echo() -> None:
    protector = FieldProtector(AESGCM.generate_key(bit_length=256))
    with pytest.raises(InvalidProtectedField, match="field text could not be stored"):
        protector.protect("message", uuid4(), "\ud800")


def test_migration_cli_suppresses_invalid_url_details() -> None:
    marker = "synthetic-database-secret"
    result = subprocess.run(
        [sys.executable, "-m", "relance.db.migrate"],
        capture_output=True,
        check=False,
        env={
            **os.environ,
            "DATABASE_URL": f"postgresql://example:{marker}@localhost:invalid/example",
        },
        text=True,
    )
    assert result.returncode == 1
    assert result.stderr.strip() == "PostgreSQL migration failed"
    assert marker not in result.stdout
