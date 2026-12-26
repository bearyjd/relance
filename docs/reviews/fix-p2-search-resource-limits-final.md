# Final defensive review

Reviewed commit: `e560a9001172ac23e73201346a1c848b2a7d50f6`

1. **High** · `tests/integration/test_search_contents_db.py:161`
   The supplied evidence contains no completed local suite result or required CI results for `e560a9001172ac23e73201346a1c848b2a7d50f6`. The candidate has yet to satisfy the explicit verification gate. Require successful completion of both on that exact commit before approval.

2. **Medium** · `relance/web/search.py:117`
   `connect_timeout=3` bounds connection polling per attempt. Psycopg resolves hostnames before that polling, so slow DNS resolution for a named Compose endpoint can exceed the four-second search deadline while holding a search slot. The supplied material omits the deployed DSN, so the endpoint’s behavior remains unverified. Apply a bounded connection strategy that covers resolution and connection attempts, and verify it against the deployed Compose configuration.

3. **Medium** · `tests/integration/test_search_contents_db.py:310`
   The test commits a real consent revocation, but the next batch contains an oversized body that the size filter already prevents from reaching decryption. The final scope check can still raise `SearchUnavailable` after a regression lets that batch proceed. Put a decryptable body in the second batch and assert that the batch itself rejects the revoked scope before decryption.

4. **Low** · `tests/integration/test_search_contents_db.py:161`
   The timeout test checks `tx.closed` after `render()` unwinds, when the outer `closing()` has already run. It would pass if the wait handler stopped force-closing the connection and left closure to the outer context. Assert that the connection is closed when the timeout reaches the query caller, and that the wait ends within a reasonable tolerance of the client deadline.

5. **Low** · `tests/integration/test_search_contents_db.py:224`
   The final-size test checks that the enlarged message is omitted, but the fixture already sets `scan_limited` during the initial scan. A regression that drops the final size-limit indicator would pass. Isolate the edit case so the initial scan is unlimited and the final size recheck must set the indicator.

VERDICT: block
