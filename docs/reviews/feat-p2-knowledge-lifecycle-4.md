# Defensive review 4

Reviewed head `848aa4fd0a83a208d317efdb445d385a9e49a3d8`.

1. **High — `relance/knowledge/proposals.py:48`.** The pre-dispatch check reads policy but does not revalidate source revisions or serialize provider handoff with ingest mutations. A source can already be edited or erased when the policy check succeeds, and consent can be revoked after that check but before handoff. The commit lock can prevent a stale candidate from being stored, but the provider has already received the text. The supplied evidence shows no configured production dispatcher. Before enabling one, order the actual handoff against ingest mutations and verify the consent generation and every included source revision at that boundary.

2. **Medium — `relance/knowledge/proposals.py:67`.** The commit lock checks whether the conversation and knowledge are currently enabled. It does not bind the write to the consent generation that authorized the snapshot. If knowledge is turned off and back on while extraction is in flight, output from the earlier authorization can still commit. Capture a monotonic policy revision in the snapshot and require it to match under the commit lock. Apply the same check at dispatch.

3. **Medium — `relance/knowledge/proposals.py:160`.** Refresh can write new citation revisions while retaining stale dependency revisions. `_save_dependencies` ignores conflicts on candidate and message ID, so an edited source that appears in a fresh extraction can acquire a new citation revision while approval still checks its old dependency revision. The refreshed candidate then fails approval. Keep cumulative message IDs for erasure and track the revisions that support the current proposal separately. Replace the current proof only when the retained text is supported by the fresh extraction.

4. **Medium — `relance/knowledge/proposals.py:112`.** The deduplication query ranks active rejection matches and pending matches together by creation time. Identical text can exist in separate candidates with disjoint citations. If the newer candidate is rejected, an extraction overlapping the older pending candidate can select and refresh that pending row despite the active rejection. Give a matching rejection priority over refresh or creation for the full 30-day window.

5. **Medium — `relance/knowledge/proposals.py:119`.** Staging can refresh a pending candidate after its 30-day deadline but before the expiry sweep runs. `_refresh` advances `updated_at`, making the same candidate reviewable again after owner actions would have rejected it as expired. Check the deadline while holding the candidate lock and expire an overdue row before staging a fresh proposal.

The supplied local and GitHub evidence records passing checks for `848aa4fd0a83a208d317efdb445d385a9e49a3d8`. The shown proposal builds its prompt and source manifest from one snapshot, supplies no caller message text, and gives the provider a deep copy. The erasure test covers a real ingest deletion through stored candidate and note redaction and queued vault retractions. Completed sink erasure, full purge, and legacy approval behavior after migration remain unverified by the supplied evidence.

VERDICT: block
