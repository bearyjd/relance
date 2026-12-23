"""Single-owner password and revocable PostgreSQL sessions."""

import argparse
import getpass
import hashlib
import hmac
import os
import secrets
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path

import psycopg
from argon2 import PasswordHasher, Type, extract_parameters
from argon2.exceptions import InvalidHashError, VerificationError
from psycopg.rows import DictRow, dict_row

from relance.db import audit
from relance.db.limits import LIMITS
from relance.db.rate import admit, utc_now

LIFETIME = 12 * 60 * 60
# The longest a browser keeps a cookie. Each successful login renews it.
DEVICE_LIFETIME = 400 * 24 * 60 * 60
LOGIN_FAILURES = 5
LOGIN_WINDOW = timedelta(seconds=60)


class InactiveSession(RuntimeError):
    """The session was revoked or expired before a mutation."""


class Sessions:
    def __init__(
        self,
        database_url: str,
        password_hash: str,
        *,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        try:
            if extract_parameters(password_hash).type != Type.ID:
                raise InvalidHashError
        except InvalidHashError:
            raise ValueError("The web password file must contain an Argon2id hash") from None
        self._database_url = database_url
        self._password_hash = password_hash
        self._hasher = PasswordHasher()
        self._clock = clock

    def device_token(self) -> str:
        """Marks a browser that has signed in before. It grants nothing but its own limit."""
        return self._digest(b"device", "")

    def take_attempt(self, *, known_device: bool) -> bool:
        """Count one password attempt before it is checked, or refuse it.

        Committed first, so a restart or a crash during the check cannot win the attempt back.
        Browsers that never signed in share a separate limit, so a stranger who keeps theirs
        full does not shut out the owner's browser.
        """
        bucket = "known" if known_device else "unknown"
        with psycopg.connect(self._database_url, **LIMITS) as connection:
            row = connection.execute(
                "SELECT attempts FROM core.login_attempts WHERE bucket = %s FOR UPDATE",
                (bucket,),
            ).fetchone()
            if row is None:
                return False
            # Read after the lock, so a wait cannot date this attempt before the ones ahead.
            attempts, allowed = admit(
                row[0], self._clock(), limit=LOGIN_FAILURES, window=LOGIN_WINDOW
            )
            connection.execute(
                "UPDATE core.login_attempts SET attempts = %s WHERE bucket = %s",
                (attempts, bucket),
            )
        return allowed

    def clear_attempts(self, *, known_device: bool) -> None:
        with psycopg.connect(self._database_url, **LIMITS) as connection:
            connection.execute(
                "UPDATE core.login_attempts SET attempts = '{}' WHERE bucket = %s",
                ("known" if known_device else "unknown",),
            )

    def password_matches(self, password: str) -> bool:
        try:
            return self._hasher.verify(self._password_hash, password)
        except (InvalidHashError, VerificationError):
            return False

    def _digest(self, purpose: bytes, token: str) -> str:
        return hmac.new(
            self._password_hash.encode(),
            purpose + b"\x00" + token.encode(),
            hashlib.sha256,
        ).hexdigest()

    def csrf(self, token: str) -> str:
        return self._digest(b"csrf", token)

    def record_failure(self, *, known_device: bool) -> None:
        with psycopg.connect(self._database_url, **LIMITS) as connection:
            audit.append(connection, "login.failed", known_browser=known_device)

    def create(self, *, known_device: bool = False) -> str:
        """Start a session for a checked password. It never exists without its audit entry."""
        token = secrets.token_urlsafe(32)
        with psycopg.connect(self._database_url, connect_timeout=3) as connection:
            connection.execute(
                "INSERT INTO core.web_sessions (token_sha256, expires_at) "
                "VALUES (%s, now() + %s * interval '1 second')",
                (self._digest(b"session", token), LIFETIME),
            )
            audit.append(connection, "login.succeeded", known_browser=known_device)
        return token

    def active(self, token: str) -> bool:
        if len(token) != 43 or not token.isascii():
            return False
        with psycopg.connect(self._database_url, connect_timeout=3) as connection:
            return (
                connection.execute(
                    "SELECT 1 FROM core.web_sessions WHERE token_sha256 = %s "
                    "AND revoked_at IS NULL "
                    "AND expires_at > now()",
                    (self._digest(b"session", token),),
                ).fetchone()
                is not None
            )

    def ready(self) -> bool:
        try:
            with psycopg.connect(self._database_url, connect_timeout=3) as connection:
                connection.execute(
                    "SELECT token_sha256, expires_at, revoked_at FROM core.web_sessions LIMIT 0"
                )
                connection.execute("SELECT bucket, attempts FROM core.login_attempts LIMIT 0")
        except psycopg.Error:
            return False
        return True

    def authorized_write[T](
        self, token: str, write: Callable[[psycopg.Connection[DictRow]], T]
    ) -> T:
        return self._authorized(token, write)

    def authorized_read[T](self, token: str, read: Callable[[psycopg.Connection[DictRow]], T]) -> T:
        return self._authorized(token, read, options="-c statement_timeout=5000")

    def _authorized[T](
        self,
        token: str,
        operation: Callable[[psycopg.Connection[DictRow]], T],
        *,
        options: str | None = None,
    ) -> T:
        digest = self._digest(b"session", token)
        with psycopg.connect(
            self._database_url, row_factory=dict_row, connect_timeout=3, options=options
        ) as conn:
            row = conn.execute(
                "SELECT 1 FROM core.web_sessions WHERE token_sha256 = %s "
                "AND revoked_at IS NULL FOR SHARE",
                (digest,),
            ).fetchone()
            valid = (
                "SELECT 1 FROM core.web_sessions "
                "WHERE token_sha256 = %s AND expires_at > clock_timestamp()"
            )
            if row is None or conn.execute(valid, (digest,)).fetchone() is None:
                raise InactiveSession
            result = operation(conn)
            if conn.execute(valid, (digest,)).fetchone() is None:
                raise InactiveSession
            return result

    def revoke(self, token: str) -> None:
        with psycopg.connect(self._database_url, connect_timeout=3) as connection:
            connection.execute(
                "UPDATE core.web_sessions SET revoked_at = now() WHERE token_sha256 = %s "
                "AND revoked_at IS NULL",
                (self._digest(b"session", token),),
            )


def main() -> None:
    parser = argparse.ArgumentParser(description="Create a Relance web password hash")
    parser.add_argument("file", type=Path)
    destination = parser.parse_args().file
    password = getpass.getpass("Relance password: ")
    if not password or password != getpass.getpass("Confirm password: "):
        raise SystemExit("Passwords must be nonempty and match")
    digest = PasswordHasher().hash(password)
    fd = os.open(destination, os.O_WRONLY | os.O_EXCL | os.O_CREAT, 0o600)
    with os.fdopen(fd, "w") as target:
        target.write(digest + "\n")


if __name__ == "__main__":
    main()
