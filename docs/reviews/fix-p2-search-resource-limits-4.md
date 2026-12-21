# Defensive review 4

Reviewed head `f6521c24fe6ee2fbfb5f9d6c2baf473ba0f22bd3`.

I found two medium-severity connection issues in `f6521c24fe6ee2fbfb5f9d6c2baf473ba0f22bd3`. The head passes the requested review threshold. The documented search deadline still has a gap during database connection setup.

1. **Medium — `relance/web/search.py:60`**. `_numeric_dsn` bounds lookup for an explicit hostname, but returns the original DSN when `host` is absent or starts with a Unix-socket prefix. Database settings supplied through libpq defaults or a service definition can therefore reach connection setup without bounded resolution. The early return also precedes the multi-host check. Connection setup uses a separate three-second timeout, and the shared deadline is installed only after it succeeds. Resolve and validate the effective endpoint before connecting, and apply the remaining wall-clock budget across resolution and connection attempts. The supplied tests cover mocked explicit-host DNS and a slow query after connection, leaving this path unverified.
2. **Medium — `relance/web/search.py:79`**. The resolver keeps only the first address. Search can become unavailable when that address is unreachable even though another address for the same database is healthy. Preserve the configured hostname for TLS identity and try validated numeric addresses within the shared deadline.

The explicit-host path invokes fixed `/usr/bin/getent` with an argument vector, a one-second lookup cap, and numeric address validation. The changed SQL uses bound parameters. The integration evidence covers savepoint lock release between batches, consent revocation before the next decryption, oversized ciphertext at both reads, and the conversation lock held through rendering. Candidate-origin notes now require a source privacy link. The supplied diff shows no weakened checks or changes to send paths.

The supplied records report successful `guard`, `eval`, `security`, and `ci` runs for this exact SHA, all listed required jobs passing, and a passing local `make check` at 85.31% coverage.

VERDICT: pass
