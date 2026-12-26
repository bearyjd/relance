import os
import secrets

import psycopg
import pytest
from argon2 import PasswordHasher

from relance.db.migrate import migrate
from relance.web.auth import InactiveSession, Sessions


def test_durable_sessions_revoke_and_invalidate_on_password_change() -> None:
    database = os.environ["DATABASE_URL"]
    migrate(database)
    hasher = PasswordHasher()
    account = Sessions(database, hasher.hash(secrets.token_urlsafe(32)))
    rotated = Sessions(database, hasher.hash(secrets.token_urlsafe(32)))
    token = account.create()
    digest = account._digest(b"session", token)
    try:
        assert account.ready()
        assert account.active(token)
        assert account.authorized_write(token, lambda connection: connection.closed) is False
        assert not rotated.active(token)
        with psycopg.connect(database) as connection:
            row = connection.execute(
                "SELECT token_sha256 FROM core.web_sessions WHERE token_sha256 = %s",
                (digest,),
            ).fetchone()
            assert row == (digest,) and row[0] != token
        account.revoke(token)
        assert not account.active(token)
        with pytest.raises(InactiveSession):
            account.authorized_write(token, lambda connection: connection.closed)
    finally:
        with psycopg.connect(database) as connection:
            connection.execute("DELETE FROM core.web_sessions WHERE token_sha256 = %s", (digest,))
