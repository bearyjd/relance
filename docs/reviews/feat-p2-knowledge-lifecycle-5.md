# Knowledge lifecycle review 5

Reviewed commit: `59c5699fa0db8825f00a8b8bbd4ce89ef74d77ab`

I reviewed the supplied diff and surrounding code for `59c5699fa0db8825f00a8b8bbd4ce89ef74d77ab`. The supplied CI results are green. Production dispatch is unwired.

1. **High** `relance/knowledge/proposals.py:61` — The four-second timeout does not enforce a transport deadline. `asyncio.timeout()` cancels the awaiting task cooperatively. A transport that delays or suppresses cancellation can keep the conversation row locked beyond four seconds, blocking ingest mutations and consent changes. If it suppresses cancellation and returns a result, `propose()` can validate and persist that result after the deadline. PostgreSQL’s `statement_timeout` does not cover time spent awaiting the provider. Give the transport an explicit submission deadline and require it to confirm that submission completed or can no longer occur before releasing the lock. Reject responses that arrive after the deadline. Use a separate response budget after acknowledged submission.

2. **Medium** `relance/knowledge/proposals.py:132` — An unchanged replay can give expired content a fresh review window. The lookup excludes overdue pending rows and rows already marked `expired`, so the same proposal with the same source revisions can fall through to insertion and receive a new reference. Preserve an erasure-aware replay record after expiry and require new evidence or an explicit owner action before reopening review.

3. **Medium** `relance/knowledge/candidates.py:116` — An active rejection can leave an identical proposal approvable. Staging permits identical text in separate pending rows when their citations do not overlap. Rejecting one suppresses subsequent staging of the matching text for 30 days, while an existing duplicate remains pending and can still be approved. Apply the active-rejection rule to existing duplicates in the same transaction, or check it at approval under the conversation lock.

The pre-invocation check uses a row lock that conflicts with the supplied ingest mutation lock. Persistence reacquires the lock and rechecks the consent generation and source revisions, so a committed disable-and-reenable invalidates stale output. Refresh replaces the current revision proofs while retaining historical source IDs for erasure, and approval checks that historical sources are still available before the collector runs.

VERDICT: block
