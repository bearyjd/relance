1. **High · `relance/crm/corrections.py:74`**  
   Feedback can bind a pre-edit excerpt to a post-edit revision. Under `READ COMMITTED`, the excerpt is read and encrypted before a separate statement snapshots dependency revisions. `record()` locks the conversation and item rows but acquires no source-row locks. If an edit commits between those reads, the saved excerpt can contain superseded text while both the loader and edit pruner see a matching revision. Capture the excerpt and the complete dependency set from one locked snapshot in the owner-action transaction. Validate that snapshot against the revisions the owner reviewed, including uncited dependencies, and hold the locks through commit.

2. **High · `relance/extraction/queue.py:96`**  
   Physical edit cleanup depends on the queue receiving `message.edited`. The supplied design says disabling a conversation hides its work events and re-enabling does not replay skipped history. If an edit event is skipped, the loader can reject the stale example while its ciphertext and lineage rows remain in the database indefinitely. Run correction cleanup in the source-mutation transaction or consume edits and erasures through a durable feed independent of extraction eligibility. Verify removal of both the correction and its lineage rows through the actual consumer path, including while a conversation is disabled. The supplied integration test calls the cleanup helper directly.

3. **Medium · `relance/crm/corrections.py:149`**  
   The loader accepts partial lineage. It requires a nonempty `source_message_ids` array and at least one revision row, then checks only the revision rows that exist. The writer populates the two representations in separate statements, and its inner join can omit a dependency whose source row disappears between them. An example can remain loadable against the surviving rows. Use a single authoritative dependency set, reject incomplete captures, and enforce exact set equality before loading if both representations remain.

4. **Medium · `relance/crm/corrections.py:84`, `relance/extraction/redaction.py:136`**  
   The excerpt is cut to 600 characters before cloud redaction. An identifier crossing that boundary can be reduced to a fragment the detector no longer recognizes, leaving private text in the redacted example payload. Detect sensitive spans before applying the excerpt bound, and omit or redact any span that intersects the boundary. The supplied diff shows payload construction without live dispatch of saved examples.

5. **Low · `relance/web/browser.py:298`**  
   The page treats `?feedback=unavailable` as proof that an item was updated and feedback could not be saved. An authenticated visit to that URL can display the same success message without a write. Use a one-time, session-bound status issued after the authorized transaction commits, and test the browser path where `record()` returns `False`.

VERDICT: block