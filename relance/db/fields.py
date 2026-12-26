"""Application-layer protection for message bodies, filenames and corrections."""

import hmac
import os
import stat
from pathlib import Path
from typing import Literal
from uuid import UUID

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

Field = Literal[
    "message",
    "filename",
    "correction_input",
    "correction_wrong",
    "correction_right",
    "signal_number",
]
NONCE_SIZE = 12
TAG_SIZE = 16


class InvalidProtectedField(ValueError):
    """A stored field could not be authenticated or decoded."""


class FieldProtector:
    """Uses a single versioned deployment key supplied through a secret file."""

    key_version = 1

    def __init__(self, key: bytes) -> None:
        if len(key) != 32:
            raise ValueError("The field key must be exactly 32 bytes")
        self._aead = AESGCM(key)
        # A separate key, so a digest says nothing about the encryption key.
        self._digest_key = hmac.digest(key, b"relance:digest-key:v1", "sha256")

    @classmethod
    def from_file(cls, path: Path) -> "FieldProtector":
        descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        try:
            metadata = os.fstat(descriptor)
            if (
                not stat.S_ISREG(metadata.st_mode)
                or metadata.st_mode & 0o077
                or metadata.st_uid != os.geteuid()
            ):
                raise ValueError("The field key file must be private and owned by the runtime user")
            with os.fdopen(descriptor, "rb", closefd=False) as secret:
                return cls(secret.read(33))
        finally:
            os.close(descriptor)

    @staticmethod
    def _context(field: Field, row_id: UUID) -> bytes:
        return b"relance:field:v1:" + field.encode("ascii") + b":" + row_id.bytes

    def digest(self, context: Literal["bridge_user"], value: str) -> str:
        """A keyed digest, for a value that is looked up but must not be guessable from a dump."""
        message = b"relance:digest:v1:" + context.encode("ascii") + b":" + value.encode("utf-8")
        return hmac.digest(self._digest_key, message, "sha256").hex()

    def protect(self, field: Field, row_id: UUID, value: str) -> bytes:
        try:
            plaintext = value.encode("utf-8")
        except UnicodeEncodeError:
            raise InvalidProtectedField("The field text could not be stored") from None
        nonce = os.urandom(NONCE_SIZE)
        return nonce + self._aead.encrypt(nonce, plaintext, self._context(field, row_id))

    def reveal(self, field: Field, row_id: UUID, ciphertext: bytes, *, key_version: int) -> str:
        if key_version != self.key_version or len(ciphertext) < NONCE_SIZE + TAG_SIZE:
            raise InvalidProtectedField("The stored field could not be read")
        try:
            plaintext = self._aead.decrypt(
                ciphertext[:NONCE_SIZE], ciphertext[NONCE_SIZE:], self._context(field, row_id)
            )
            return plaintext.decode("utf-8")
        except (InvalidTag, UnicodeDecodeError):
            raise InvalidProtectedField("The stored field could not be read") from None
