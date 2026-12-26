# Extraction leases final review

Reviewed commit `5130265322744532c52cd899539e5d5fd3ddbfcf`.

Defensive review of `5130265322744532c52cd899539e5d5fd3ddbfcf`, based on the supplied diff and design. Test execution is unverified.

1. **Medium** `relance/extraction/leases.py:73` — Ready quote retraction work gets priority only when the pending row has no ordinary activity timestamp. When a quote erasure coalesces into an existing ordinary job, the upsert can retain that timestamp and leave the job subject to the ordinary idle gate. This delays the refresh even after its retry time arrives. Track pending quote retraction explicitly, preserve provider backoff and ordinary activity independently, and test a coalesced job competing with a full batch of ready ordinary jobs.
2. **Low** `tests/integration/test_extraction_queue_db.py:319` — The populated `0006` upgrade test checks retry state and two lease columns. It would still pass if `lease_scope_xid` were initialized incorrectly, and it leaves the migrated row in backoff throughout. Assert the scope column starts null and verify the migrated job can be claimed and released once eligible, with its retry state intact.

The change adds metadata-only claim, defer, and token-based release operations. It introduces no callback, acknowledgement, derivative write, source-text read, or external dispatch. Claim and defer check the enabled allowlist row version. Consuming a change to a leased source clears the entire batch token. Future dispatch must independently check current ingest authorization and revisions for every source it will use, including context outside the claimed jobs. The consumed feed watermark can lag a committed ingest change.

VERDICT: pass