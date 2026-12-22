# Knowledge lifecycle review 7

Reviewed commit: `e9f88b9b3f66d8a2b15308e2e0bbaf59c1b17189`

1. **High — `relance/knowledge/dispatch.py:32`, `relance/knowledge/proposals.py:94`.** The deadline now starts before the final locked read, fixing the original stall window. The session check still cannot establish that PostgreSQL holds the lock when the write happens. `INTRANS` is cached client state, and a socket can remain unreadable after the server has released the lock but before the disconnect reaches the client. The process can also be paused between the final checks and the write. In either case, a future transport could hand off private text after a consent change or erasure has committed. Keep production dispatch unwired until consent mutations and the irreversible handoff share an authoritative ordering boundary. The subscription transports do not implement `KnowledgeTransport`, so the supplied head has no active production disclosure path.

2. **Medium — `relance/knowledge/proposals.py:102`, `relance/knowledge/dispatch.py:57`.** The response now starts after lock release when `submit()` returns a cold coroutine, as the supplied providers do. The protocol still accepts an already-running task, which can begin response work while the connection is releasing the lock. Late submission results have a cleanup callback, but it ignores custom awaitables and cancels futures without consuming their eventual exceptions. Require a deferred response factory with explicit disposal, invoke it after lock release, and retain ownership of cancelled tasks until their outcomes are consumed.

3. **Medium — `relance/knowledge/proposals.py:242`.** The offer-history trigger preserves earlier versioned citations across refreshes, and the legacy fallback matches unchanged citations without recorded revisions. A separate suppression gap remains because `_stage()` can refresh a live match before calling `_lapsed()`. A live candidate that shares a citation can therefore be refreshed and have its review window extended using only evidence already offered by an expired candidate. Apply the expiry check before refreshing a pending match as well as before inserting a candidate.

**Duplicate-rejection test verified.** The integration fixture copies both citation and dependency version proofs. After undoing the rejection, the test approves the same duplicate inside a rolled-back transaction, demonstrating that its source proof is valid and that the rejection was the reason approval failed. `tests/integration/test_knowledge_proposal_db.py:243`

VERDICT: block
