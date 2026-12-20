The earlier high-severity concurrency finding is fixed in the supplied diff. The remaining findings concern a schema invariant, file-descriptor cleanup, and migration test coverage.

| Severity | File and line | Failure mode | Defensive fix |
|---|---|---|---|
| Medium | `relance/db/migrations/versions/0001_initial.sql:61` | The deduplication constraint trusts `author_key`, but the schema allows it to disagree with `from_me` or `author_identity_id`. Inconsistent keys can admit duplicate messages or make distinct authors’ messages collide. | Add a `CHECK` requiring `author_key = 'me'` for outgoing messages and `author_key = author_identity_id::text` for incoming messages. |
| Medium | `tests/integration/test_schema.py:25` | The concurrent calls can pass without exercising a lock wait. The rerun happens before any data is committed, and the test never verifies that a failure rolls back both DDL and revision state. | Coordinate two migrators on a fresh database so the test observes the second waiting. Verify that an injected migration failure rolls back both schema and revision changes, then verify that a successful rerun preserves a committed synthetic row. |
| Low | `relance/db/fields.py:34` | `os.fdopen()` can raise before the context manager takes ownership, for example when the opened path is a directory. The raw descriptor can then leak. | Keep ownership of the descriptor in a `try/finally`. Validate it with `os.fstat()` before wrapping it, and use `closefd=False` so the `finally` block closes it on every path. |

The migration now selects `READ COMMITTED` before opening the transaction, takes the advisory transaction lock before Alembic checks the revision, and keeps DDL and revision tracking in the same transaction. Alembic explicitly uses `public.alembic_version`, identity deletion is restricted while messages reference it, and messages, attachments, and corrections all have positive key-version columns.

The CLI emits a generic error for the covered failures, and the malformed-URL test checks for credential disclosure. The field helper validates the opened key file’s type, owner, and permissions before reading it, and converts invalid Unicode input into a generic field error.

The storage test covers the present migration and helper scope by encrypting synthetic message bodies and filenames, inserting the resulting bytes, and checking round trips and export output. Planned writer integration is outside this diff. Production writes for messages, filenames, and corrections, including their failure logging, remain unverified.

VERDICT: pass