# Final defensive review

Reviewed commit: `80fbd7b2baee7d00bb4122561d01e0da7b28eaa3`

Reviewed commit `80fbd7b2baee7d00bb4122561d01e0da7b28eaa3` from the supplied material. Search covers items, saved notes and messages in an explicitly selected conversation. Pending candidates are deferred as specified.

1. **Medium** — `relance/web/search.py:220`. The saved-note query treats an empty candidate privacy relation as valid. A candidate-origin note with missing provenance can remain searchable after a source is erased because the final query has no link to check. Require verified, complete provenance before displaying candidate-origin notes. Add coverage for missing provenance and for erasure of a privacy dependency that was never cited.

2. **Medium** — `relance/web/search.py:237`. The message cursor can keep reading its earlier snapshot after an owner disables the conversation or a remote deletion commits. The final locked read protects the rendered response, but the scan can still decrypt ciphertext from that snapshot. Fetch and decrypt bounded batches under a conversation lock with a fresh consent and body check for each batch. Keep the final locked reread.

3. **Medium** — `relance/web/search.py:73` and `relance/web/search.py:111`. The four-second budget is checked between operations. A single decrypt, excerpt calculation or template render can overrun it. Concurrent requests can each hold a database connection, and the final phase locks up to 100 conversations solely to populate the dropdown. Bound concurrent searches and the bytes processed per request. Hold final locks for conversations that supply result content.

4. **Low** — `relance/web/search.py:111` and `relance/web/templates/search.html:9`. The POST dropdown silently drops enabled conversations beyond the first 100. Owners with more than 100 enabled conversations lose the ability to select those scopes from the results page. Paginate the selector or provide an enabled-conversation lookup.

The POST uses the shared authenticated form handler, and the supplied route tests cover missing authentication, invalid CSRF, escaped output and `no-store`. The final reads and template render run under conversation locks that conflict with the shown ingest writer. The copied-role test exercises `_find` under the restricted role. It leaves final rendering under that role and citation-only source erasure unverified.

VERDICT: pass
